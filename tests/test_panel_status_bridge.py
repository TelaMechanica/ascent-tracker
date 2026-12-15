"""Real Linux pseudo-terminal and status worker, no receiver or Tracker installation."""
import os
from contextlib import contextmanager
from pathlib import Path
from select import select
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time
import unittest

import panel_station as panel
from test_panel_only import CHILD


def frame(op, payload):
    return bytes((254, 239, op, 0, len(payload))) + payload + sum(payload).to_bytes(2, 'big') + b'\r\n'


@unittest.skipUnless(sys.platform == 'linux' and shutil.which('cc'), 'Linux native bridge fixture')
class StatusBridge(unittest.TestCase):
    def setUp(self):
        import termios
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reply = self.root / 'panel-reply.sock'
        self.station = self.root / 'panel-station.sock'
        self.binary = self.root / 'status'
        source = Path(__file__).resolve().parents[1] / 'receiver/panel_status.c'
        sp.run(['cc', '-std=c11', '-D_DEFAULT_SOURCE', '-Wall', '-Wextra',
                '-Werror', '-ffunction-sections', '-fdata-sections', '-Wl,--gc-sections', '-Os',
                f'-DTRACKER_RUNTIME_DIR="{self.root}"', source, '-o', self.binary], check=True)
        self.master, self.slave = os.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(lambda: os.close(self.slave) if self.slave is not None else None)
        self.attrs = termios.tcgetattr(self.slave)
        self.addCleanup(lambda: self.assertEqual(termios.tcgetattr(self.slave), self.attrs))

    def start(self, *cmd, **kwargs):
        proc = sp.Popen(cmd, stdin=sp.PIPE, **kwargs)
        def cleanup():
            proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3)
        self.addCleanup(cleanup)
        return proc

    def bridge(self):
        return self.start(self.binary, str(self.slave), pass_fds=(self.slave,))

    def wait_for(self, path, proc):
        deadline = time.monotonic() + 3
        while not path.is_socket():
            self.assertIsNone(proc.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)

    def read(self):
        data = b''
        while len(data) < 66:
            self.assertTrue(select([self.master], [], [], 2)[0])
            data += os.read(self.master, 66 - len(data))
        self.assertEqual(data, frame(0xf2, data[5:-4]))
        return panel.unpack(data[5:-4])

    def test_repeated_acquisition_and_release(self):
        import termios
        shutil.copyfile(panel.__file__, self.root / 'panel_station.py')
        worker = self.start(sys.executable, '-IBS', '-c', CHILD, str(self.root))
        self.wait_for(self.station, worker)
        for turn in range(3):
            owner = self.bridge()
            self.wait_for(self.reply, owner)
            self.assertEqual(self.bridge().wait(timeout=3), 1)
            self.assertEqual(termios.tcgetattr(self.slave)[4], termios.B115200)
            request = frame(0x72, panel.message(panel.ROWS, turn + 1))
            os.write(self.master, request[:-3] + bytes(3))
            os.write(self.master, frame(0x72, panel.message(panel.SET, 100)))
            os.write(self.master, request[:6])
            os.write(self.master, request[6:])
            kind, seq, metres, payload = self.read()
            self.assertEqual((kind, seq, metres), (panel.ROW_SNAPSHOT, turn + 1, 0))
            self.assertEqual(payload[:6], panel.DEFAULT_ROWS + bytes((1, 9)))
            self.assertFalse(select([self.master], [], [], .05)[0])
            if turn == 0:
                owner.stdin.close()
            elif turn == 1:
                owner.terminate()
            else:
                worker.terminate()
                self.assertEqual(worker.wait(timeout=3), 0)
            self.assertEqual(owner.wait(timeout=3), int(turn == 2))
            self.assertFalse(self.reply.exists())
            self.assertEqual(termios.tcgetattr(self.slave), self.attrs)

    def test_preserve_existing_and_replacement_sockets(self):
        self.assertEqual(self.bridge().wait(timeout=3), 1)
        peer = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        peer.bind(str(self.station))
        self.reply.touch()
        self.assertEqual(self.bridge().wait(timeout=3), 1)
        self.assertTrue(self.reply.is_file())
        self.reply.unlink()
        owner = self.bridge()
        self.wait_for(self.reply, owner)
        for kind in (panel.GET, panel.SET, panel.FIELDS):
            os.write(self.master, frame(0x72, panel.message(kind, 4)))
        self.assertFalse(select([peer], [], [], .1)[0])
        request = panel.message(panel.ROWS, 4)
        os.write(self.master, frame(0x72, request[:-4] + bytes(4)))
        self.assertFalse(select([peer], [], [], .1)[0])
        os.write(self.master, frame(0x72, request))
        peer.settimeout(2)
        self.assertEqual(peer.recv(128), request)
        for kind, sequence in [(panel.SAVED, 4), (panel.PANEL_SNAPSHOT, 4),
                               (panel.ROW_SNAPSHOT, 5)]:
            peer.sendto(panel.message(kind, sequence), str(self.reply))
        self.assertFalse(select([self.master], [], [], .1)[0])
        good = panel.message(panel.ROW_SNAPSHOT, 4)
        peer.sendto(good[:-4] + bytes(4), str(self.reply))
        peer.sendto(good, str(self.reply))
        peer.sendto(good, str(self.reply))
        self.assertEqual(self.read(), panel.unpack(good))
        self.assertFalse(select([self.master], [], [], .1)[0])
        self.reply.unlink()
        successor = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        successor.bind(str(self.reply))
        self.assertEqual(owner.wait(timeout=3), 1)
        self.assertTrue(self.reply.is_socket())

    def test_silent_link_releases_port(self):
        peer = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        peer.bind(str(self.station))
        owner = self.bridge()
        self.wait_for(self.reply, owner)
        self.assertEqual(owner.wait(timeout=9), 1)
        self.assertFalse(self.reply.exists())

    @contextmanager
    def stock_test(self):
        from unittest.mock import patch
        import panel_status_session as session
        import termios
        import threading
        import contextlib
        shutil.copyfile(panel.__file__, self.root / 'panel_station.py')
        lock = self.root / 'lock'
        stage = self.root / 'stage'
        stage.mkdir()
        proc = self.root / 'proc'
        proc.mkdir()
        (proc / str(os.getpid())).symlink_to('/proc/self')
        uart = Path(os.ttyname(self.slave))
        # Stock is simulated by this process opening and yielding its one slave.
        # Use real proc entries for both it and the native reader.
        inspect = session.owners
        spawn = session.child
        @contextlib.contextmanager
        def child(command, **kwargs):
            with spawn(command, **kwargs) as handle:
                (proc / str(handle.pid)).symlink_to(f'/proc/{handle.pid}')
                yield handle
        def stock():
            if lock.is_file() and self.slave is not None:
                os.close(self.slave)
                self.slave = None
            elif not lock.exists() and self.slave is None:
                self.slave = os.open(uart, os.O_RDWR | os.O_NOCTTY)
            return inspect()
        hook = self.root / 'hook'
        install = self.root / 'widgets/.tracker-install.lock'
        install.parent.mkdir()
        install.touch()
        with patch.multiple(session, UART=uart, LOCK=lock, RUNTIME=self.root, PROC=proc,
                            STOCK=Path(sys.executable).resolve(), STAGE=stage, ABSENT=(hook,),
                            TRACKER=self.root / 'widgets/tracker', child=child, owners=stock,
                            worker_command=lambda: [sys.executable, '-IBS', '-c', CHILD, str(self.root)]), \
                patch.object(session.subprocess, 'run', return_value=sp.CompletedProcess([], 1)):
            yield session, lock, hook, install, inspect, proc

    def test_authorized_rearm(self):
        import errno
        import fcntl
        import threading
        import termios

        with self.stock_test() as (session, lock, _, _, _, proc):
            boot = '12345678-1234-1234-1234-123456789abc'
            path = proc/'sys/kernel/random/boot_id'
            path.parent.mkdir(parents=True)
            path.write_text(boot)
            digest = bytes(range(32))
            permit = (boot, '1.18.5', digest.hex())
            armed = self.root/'after-unload'
            done = threading.Event()
            errors = []

            def until(predicate):
                end = time.monotonic()+4
                while not predicate():
                    self.assertLess(time.monotonic(), end)
                    time.sleep(.01)

            def query():
                # A pseudo-terminal can report EIO between owners.
                buf = b''
                end = time.monotonic()+4
                while len(buf) < 13:
                    self.assertLess(time.monotonic(), end)
                    if not select([self.master], [], [], .05)[0]:
                        continue
                    try:
                        buf += os.read(self.master, 13-len(buf))
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        time.sleep(.01)
                self.assertEqual(buf, frame(0xf6, buf[5:9]))
                return buf[5:9]

            def respond():
                try:
                    previous = bytes(4)
                    for seq in range(1, 5):
                        if seq > 1:
                            until(armed.exists)
                            self.assertFalse(self.reply.exists())
                            self.assertEqual(termios.tcgetattr(self.slave), self.attrs)
                            with armed.open('rb') as request:
                                self.assertEqual(request.readline(), f'panel-wait-v1:{boot}:{os.getpid()}\n'.encode())
                                fcntl.flock(request, fcntl.LOCK_EX)
                                nonce = query()
                                self.assertNotEqual(nonce, previous)
                                self.assertFalse(self.reply.exists())
                                os.write(self.master, frame(0x76, bytes((1, 1, 5))+previous+digest))
                                time.sleep(.05)
                                self.assertFalse(self.reply.exists())
                                self.assertEqual(request.readline(), b'')
                                reply = frame(0x76, bytes((1, 1, 5))+nonce+digest)
                                os.write(self.master, reply[:11])
                                time.sleep(.01)
                                os.write(self.master, reply[11:])
                                until(lambda: request.readline() == b'panel-active\n')
                        else:
                            nonce = query()
                            os.write(self.master, frame(0x76, bytes((1, 1, 5))+nonce+digest))
                            until(self.reply.is_socket)
                            time.sleep(.05)
                        previous = nonce
                        os.write(self.master, frame(0x72, panel.message(panel.REPORT, seq)))
                        self.assertEqual(self.read()[:3], (panel.WAITING, seq, 0))
                        if seq == 4:
                            path.write_text('changed')
                            until(lambda: not lock.exists())
                            return
                        with lock.open('rb') as handle:
                            handle.readline()
                            fcntl.flock(handle, fcntl.LOCK_EX)
                            until(lambda: handle.readline() == b'stock-returned\n')
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    done.set()

            thread = threading.Thread(target=respond)
            thread.start()
            try:
                session.supervise(lambda: permit if not done.is_set() else None, self.binary, start_now=True)
            finally:
                thread.join()
            if errors:
                raise errors[0]
            self.assertFalse(armed.exists())
            self.assertFalse(lock.exists())
            self.assertFalse(self.reply.exists())
            self.assertIsNotNone(self.slave)

    def test_unapproved_and_mismatched_build(self):
        import threading
        import termios
        with self.stock_test() as (session, lock, _, _, _, proc):
            boot = '12345678-1234-1234-1234-123456789abc'
            path = proc/'sys/kernel/random/boot_id'
            path.parent.mkdir(parents=True)
            path.write_text(boot)
            session.supervise(lambda: None, self.binary, start_now=True)
            session.supervise(lambda: ('a'+boot[1:], '1.18.4', 'a'*64), self.binary, start_now=True)
            self.assertFalse(lock.exists())
            self.assertFalse(select([self.master], [], [], .05)[0])
            sent = threading.Event()

            def wrong_build():
                end = time.monotonic()+2
                while time.monotonic() < end:
                    if select([self.master], [], [], .02)[0]:
                        try:
                            data = os.read(self.master, 13)
                        except OSError:
                            continue
                        if len(data) == 13:
                            for version, image in ((4, 'b'), (5, 'a')):
                                payload = bytes((1, 1, version)) + data[5:9] + bytes.fromhex(image*64)
                                os.write(self.master, frame(0x76, payload))
                            sent.set()
                            return

            thread = threading.Thread(target=wrong_build)
            thread.start()
            try:
                with self.assertRaisesRegex(RuntimeError, 'build unconfirmed'):
                    session.supervise(lambda: (boot, '1.18.4', 'a'*64), self.binary, start_now=True)
            finally:
                thread.join()
            self.assertTrue(sent.is_set())
            self.assertFalse(self.reply.exists())
            self.assertFalse(lock.exists())
            self.assertEqual(termios.tcgetattr(self.slave), self.attrs)

    def test_supervised_stock_handoff(self):
        from unittest.mock import patch
        import termios
        import threading
        with self.stock_test() as (session, lock, hook, install, inspect, proc):
            hook.symlink_to('missing')
            with self.assertRaises(RuntimeError):
                session.run(lambda: True, self.binary)
            self.assertFalse(lock.exists())
            hook.unlink()
            # A Tracker transaction has already checked that the display is free.
            import fcntl
            with install.open('rb') as writer:
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    with session.lease(lambda: True):
                        self.fail('Panel handoff overlapped a Tracker transaction')
                self.assertFalse(lock.exists())
                self.assertIsNotNone(self.slave)
            install.unlink()
            install.symlink_to('missing')
            with self.assertRaises((OSError, RuntimeError)):
                with session.lease(lambda: True):
                    self.fail('Panel accepted a dangling installation lock')
            self.assertFalse(lock.exists())
            install.unlink()
            # On a clean receiver, leave the missing lock absent.
            with session.lease(lambda: True):
                self.assertTrue(lock.exists())
            self.assertFalse(install.exists())
            stock_owner = session.stock_owner
            def replacement():
                current = stock_owner()
                install.with_suffix('.next').touch()
                install.with_suffix('.next').replace(install)
                return current
            for _ in range(2):
                with patch.object(session, 'stock_owner', side_effect=replacement):
                    with self.assertRaisesRegex(RuntimeError, 'Tracker installation'):
                        with session.lease(lambda: True):
                            self.fail('Install lock changed while obtaining display lease')
                self.assertFalse(lock.exists())
                self.assertTrue(install.exists())
                self.assertIsNotNone(self.slave)
            for retired in ('.tracker-retired', '.tracker-package-retired'):
                tree = install.parent / retired
                tree.mkdir()
                with self.assertRaises(RuntimeError):
                    with session.lease(lambda: True):
                        self.fail('Retirement still in progress')
                self.assertFalse(lock.exists())
                tree.rmdir()
            # A different owner may take the lock after the first check.
            lock.write_bytes(b'other')
            with patch.object(session, "owners", inspect), self.assertRaises(FileExistsError):
                session.run(lambda: True, self.binary)
            self.assertEqual(lock.read_bytes(), b'other')
            lock.unlink()
            for seq in (10, 11, 12, 13, 14, 15):
                done = threading.Event()
                errors = []
                def simulate():
                    try:
                        end = time.monotonic() + 3
                        while not self.reply.is_socket():
                            self.assertLess(time.monotonic(), end)
                            time.sleep(.01)
                        time.sleep(.05)
                        os.write(self.master, frame(0x72, panel.message(panel.REPORT, seq)))
                        self.assertEqual(self.read()[:3], (panel.WAITING, seq, 0))
                        os.write(self.master, frame(0x72, panel.message(panel.PANEL_ROWS, seq,
                                 revision=panel.DEFAULT_ROWS + bytes(28))))
                        self.assertEqual(self.read()[:3], (panel.PANEL_SNAPSHOT, seq, 0))
                        if seq >= 13:
                            with install.open('rb') as writer, lock.open('rb') as request:
                                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                marker = request.readline()
                                self.assertEqual(marker, f'panel-status-v1:{os.getpid()}:{os.getpid()}\n'.encode())
                                fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                limit = time.monotonic() + 3
                                while request.readline() != b'stock-returned\n':
                                    self.assertLess(time.monotonic(), limit)
                                    time.sleep(.02)
                                self.assertFalse(lock.exists())
                                self.assertIsNotNone(self.slave)
                                self.assertFalse(self.reply.exists())
                                self.assertFalse(self.station.exists())
                    except BaseException as error:
                        errors.append(error)
                    finally:
                        done.set()
                responder = threading.Thread(target=simulate)
                responder.start()
                try:
                    session.run(lambda: not done.is_set(), self.binary)
                finally:
                    responder.join()
                if errors:
                    raise errors[0]
                self.assertFalse(lock.exists())
                self.assertFalse(self.reply.exists())
                self.assertFalse(self.station.exists())
                self.assertEqual(termios.tcgetattr(self.slave), self.attrs)

    def test_independent_worker_exits_on_parent_pipe_loss(self):
        import panel_status_session as session
        shutil.copyfile(panel.__file__, self.root / 'panel_station.py')
        source = Path(session.__file__).read_text()
        # Relocate only the socket directory in this isolated service process.
        source = source.replace("Path('/tmp/ascent-panel')", f'Path({str(self.root)!r})')
        path = self.root / 'panel_status_session.py'
        path.write_text(source)
        proc = self.start(sys.executable, '-IBS', path)
        self.wait_for(self.station, proc)
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=2), 0)
        self.assertFalse(self.station.exists())

    def test_failed_or_withdrawn_unload_never_acknowledges(self):
        import fcntl
        from unittest.mock import patch
        import panel_status_session as session

        path = self.root / 'after-unload'
        for case in ('replaced', 'withdrawn', 'busy', 'failed'):
            with self.subTest(case=case):
                handles = []

                def signal(_):
                    request = path.open('rb')
                    handles.append(request)
                    fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if case == 'replaced':
                        path.unlink()
                        path.write_bytes(b'other')

                def provider(allowed, binary, *, ready):
                    self.assertIn(case, ('withdrawn', 'failed'))
                    if case == 'failed':
                        raise RuntimeError('startup failed')
                    fcntl.flock(handles[0], fcntl.LOCK_UN)
                    ready()

                with patch.multiple(session, RUNTIME=self.root, run=provider,
                                    available=lambda: case != 'busy', owners=lambda: [1]), \
                        patch.object(session.time, 'sleep', signal):
                    try:
                        with self.assertRaises(RuntimeError):
                            session.after_unload(lambda: True, self.binary)
                        self.assertEqual(len(handles), 1)
                        self.assertNotIn(b'panel-active', handles[0].read())
                        if case == 'replaced':
                            self.assertEqual(path.read_bytes(), b'other')
                            path.unlink()
                        self.assertFalse(path.exists())
                    finally:
                        for handle in handles:
                            handle.close()

    def test_unload_request_is_boot_bound_one_shot_and_revocable(self):
        import fcntl
        import threading
        from unittest.mock import patch
        import panel_status_session as session
        path = self.root / 'after-unload'
        boot = (Path('/proc/sys/kernel/random/boot_id').read_text().strip())
        enabled = threading.Event()
        enabled.set()
        calls = []
        errors = []
        def provider(allowed, binary, *, ready):
            self.assertTrue(allowed())
            calls.append(binary)
            ready()
        def serve():
            try:
                session.after_unload(enabled.is_set, self.binary)
            except Exception as exc:
                errors.append(exc)
        with patch.multiple(session, RUNTIME=self.root, run=provider, available=lambda: True, owners=lambda: [1]):
            for index in range(3):
                thread = threading.Thread(target=serve)
                thread.start()
                try:
                    end = time.monotonic() + 3
                    while not path.exists() or not path.read_bytes():
                        if errors:
                            raise errors[0]
                        self.assertLess(time.monotonic(), end)
                        time.sleep(.01)
                    with path.open('rb') as request:
                        self.assertEqual(request.readline(), f'panel-wait-v1:{boot}:{os.getpid()}\n'.encode())
                        with self.assertRaises(FileExistsError):
                            session.after_unload(enabled.is_set, self.binary)
                        time.sleep(.15)
                        self.assertEqual(len(calls), index)
                        fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        thread.join(3)
                        self.assertFalse(thread.is_alive())
                        self.assertFalse(errors)
                        self.assertEqual(request.readline(), b'panel-active\n')
                        self.assertFalse(path.exists())
                        self.assertEqual(len(calls), index + 1)
                finally:
                    enabled.clear()
                    thread.join(3)
                    enabled.set()
            thread = threading.Thread(target=serve)
            thread.start()
            time.sleep(.15)
            enabled.clear()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertFalse(path.exists())
            self.assertFalse(errors)
            self.assertEqual(len(calls), 3)
