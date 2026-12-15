"""Check tracker.local using two isolated Linux links and the shipped zeroconf wheel."""
from contextlib import ExitStack
from importlib.util import find_spec
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
from threading import Event
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
LINKS = (('wlan0', 'sta0', '192.168.10.1', '192.168.10.2'),
         ('eth0', 'sta1', '192.168.20.1', '192.168.20.2'))
GROUP = '224.0.0.251'


def query(interface, client, expected, multicast):
    from zeroconf import DNSAddress, DNSIncoming
    # The high-port legacy query receives an individually correlated unicast
    # response. Also exercise the normal multicast question from port 5353.
    query_id = 0 if multicast else 0x5354
    wire = struct.pack('!6H', query_id, 0, 1, 0, 0, 0) + b'\x07tracker\x05local\0\0\x01\0\x01'
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b'\0')
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(client))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        if multicast:
            sock.bind(('', 5353))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(GROUP) + socket.inet_aton(client))
        else:
            sock.bind((client, 0))
        sock.settimeout(.35)
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            sock.sendto(wire, (GROUP, 5353))
            try:
                while True:
                    packet, origin = sock.recvfrom(9000)
                    incoming = DNSIncoming(packet)
                    if not incoming.valid or not incoming.is_response() or incoming.id != query_id:
                        continue
                    records = {socket.inet_ntoa(record.address) for record in incoming.answers()
                               if isinstance(record, DNSAddress) and record.type == 1 and
                               record.name.lower() == 'tracker.local.'}
                    if records:
                        if records != {expected} or origin[0] != expected:
                            raise AssertionError(f'{interface} received {records} from {origin[0]}')
                        return
            except socket.timeout:
                pass
    raise AssertionError(f'No {"multicast" if multicast else "unicast"} answer for tracker.local on {interface}')


def other_service(address, marker):
    from zeroconf import IPVersion, ServiceInfo, Zeroconf
    done = Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    with Zeroconf(interfaces=[address], ip_version=IPVersion.V4Only) as dns:
        service = ServiceInfo('_http._tcp.local.', 'Existing._http._tcp.local.', server='tracker.local.',
                              addresses=[socket.inet_aton(address)], port=8080)
        dns.register_service(service)
        Path(marker).touch()
        done.wait(15)


def stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def isolated_links():
    def run(*args):
        subprocess.run(args, check=True, timeout=30)
    with ExitStack() as processes:
        # The parent unshare created a new user and network namespace. This
        # second network namespace represents a client connected on both links.
        holder = subprocess.Popen(['unshare', '-n', 'sleep', '45'])
        processes.callback(stop, holder)
        deadline = time.monotonic() + 3
        while os.readlink(f'/proc/{holder.pid}/ns/net') == os.readlink('/proc/self/ns/net'):
            if time.monotonic() >= deadline:
                raise AssertionError('Client namespace failed to start')
            time.sleep(.01)
        client = ['nsenter', '-t', str(holder.pid), '-n']
        run('ip', 'link', 'set', 'lo', 'up')
        run(*client, 'ip', 'link', 'set', 'lo', 'up')
        responders = []
        for receiver_if, client_if, receiver_ip, client_ip in LINKS:
            run('ip', 'link', 'add', receiver_if, 'type', 'veth', 'peer', 'name', client_if)
            run('ip', 'link', 'set', client_if, 'netns', str(holder.pid))
            run('ip', 'addr', 'add', receiver_ip + '/24', 'dev', receiver_if)
            run('ip', 'link', 'set', receiver_if, 'up')
            run(*client, 'ip', 'addr', 'add', client_ip + '/24', 'dev', client_if)
            run(*client, 'ip', 'link', 'set', client_if, 'up')
            child = subprocess.Popen([sys.executable, str(ROOT / 'host/station_supervisor.py'),
                                      '--announce', receiver_if, receiver_ip])
            processes.callback(stop, child)
            responders.append(child)
        for _, client_if, receiver_ip, client_ip in LINKS:
            run(*client, sys.executable, __file__, '--query', client_if, client_ip, receiver_ip)
        stop(responders[0])
        run(*client, sys.executable, __file__, '--query', LINKS[1][1], LINKS[1][3], LINKS[1][2])
        # A preexisting host using the same hostname but a different service instance
        # must retain it when Tracker subsequently joins that link.
        marker = Path(processes.enter_context(tempfile.TemporaryDirectory())) / 'registered'
        existing = subprocess.Popen([*client, sys.executable, __file__, '--other', LINKS[0][3], str(marker)])
        processes.callback(stop, existing)
        deadline = time.monotonic() + 5
        while not marker.exists():
            if existing.poll() is not None or time.monotonic() >= deadline:
                raise AssertionError('Existing fixture service did not register')
            time.sleep(.05)
        conflict = subprocess.run([sys.executable, str(ROOT / 'host/station_supervisor.py'),
                                   '--announce', LINKS[0][0], LINKS[0][2]], capture_output=True, timeout=6)
        if conflict.returncode == 0 or b'already in use on wlan0' not in conflict.stderr:
            raise AssertionError('Tracker did not defer to the existing hostname')



class StationMdnsLinkTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith('linux') and find_spec('zeroconf') is not None,
                         'Requires Linux and the receiver zeroconf package')
    def test_independent_multicast_and_unicast_answers_on_both_links(self):
        if not all(shutil.which(tool) for tool in ('ip', 'nsenter', 'unshare')):
            self.skipTest('Requires unshare, nsenter and iproute2')
        if subprocess.run(['unshare', '-Urn', 'true'], capture_output=True).returncode:
            self.skipTest('User network namespaces unavailable')
        subprocess.run(['unshare', '-Urn', sys.executable, __file__, '--isolated'], check=True, timeout=40)


if __name__ == '__main__':
    if sys.argv[1:] == ['--isolated']:
        isolated_links()
    elif sys.argv[1:2] == ['--other']:
        other_service(*sys.argv[2:])
    elif sys.argv[1:2] == ['--query']:
        query(*sys.argv[2:], False)
        query(*sys.argv[2:], True)
