"""Run the station settings and advertise the receiver's reachable local addresses."""
import fcntl
from ipaddress import IPv4Interface
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

from station_page import LOCAL_NETWORKS

HERE = Path(__file__).resolve().parent
CONTROLS = ('/tmp/var/run/hostapd', '/tmp/ascent-netrunner-ap-v1/control',
            '/usrdata/ascent/netrunner/control', '/var/run/hostapd')


def interface_address(interface):
    """Return the actual interface address and mask. Reject public or invalid subnets."""
    request = struct.pack('256s', interface.encode('ascii'))
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            def lookup(operation):
                info = fcntl.ioctl(sock.fileno(), operation, request)
                return socket.inet_ntoa(info[20:24])
            local = IPv4Interface(lookup(0x8915) + '/' + lookup(0x891b))  # SIOCGIFADDR / SIOCGIFNETMASK
        if any(local.network.subnet_of(network) for network in LOCAL_NETWORKS):
            return local
    except (OSError, ValueError):
        pass
    return None


def ap_address():
    """Require an active, protected wlan0 AP before exposing a writable page."""
    for control in CONTROLS:
        if not Path(control, 'wlan0').is_socket():
            continue
        command = ['hostapd_cli', '-p', control, '-i', 'wlan0']
        try:
            def fields(action):
                value = subprocess.check_output(command + [action], stderr=subprocess.DEVNULL, timeout=2)
                return dict(line.split(b'=', 1) for line in value.splitlines() if b'=' in line)
            if fields('status').get(b'state') == b'ENABLED' and fields('get_config').get(b'wpa') in (b'2', b'3'):
                return interface_address('wlan0')
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def ethernet_address():
    try:
        if Path('/sys/class/net/eth0/operstate').read_text().strip() == 'up':
            return interface_address('eth0')
    except OSError:
        pass
    return None


def announce(interface, address):
    from zeroconf import AddressResolver, IPVersion, ServiceInfo, Zeroconf

    class LinkZeroconf(Zeroconf):
        def start(self):
            # Pinned zeroconf 0.154 creates a wildcard receive socket even for one IP.
            # Bind both its receive and reply sockets before it hands them to asyncio.
            listener = self.engine._listen_socket
            senders = self.engine._respond_sockets
            sockets = [sock for sock in [listener, *senders] if sock is not None]
            try:
                if listener is None or len(senders) != 1:
                    raise OSError('The selected link has no multicast responder socket')
                for sock in sockets:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b'\0')
            except OSError:
                for sock in sockets:
                    sock.close()
                raise
            super().start()

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    with LinkZeroconf(interfaces=[address], ip_version=IPVersion.V4Only) as dns:
        # The library probes the DNS-SD service instance. Also check for an existing
        # tracker.local host with a different service name on this particular link.
        host = AddressResolver('tracker.local.')
        host.request(dns, 1000)
        if any(answer != address for answer in host.parsed_addresses()):
            raise RuntimeError(f'tracker.local is already in use on {interface}')
        if stop.is_set():
            return
        service = ServiceInfo('_http._tcp.local.', 'Tracker._http._tcp.local.',
                              server='tracker.local.', addresses=[socket.inet_aton(address)], port=80)
        dns.register_service(service, ttl=30)
        try:
            stop.wait()
        finally:
            dns.unregister_service(service)


def listener_present(address, pid):
    """A different HTTP service holding port 80 must never trigger our advertisement."""
    target = socket.inet_aton(address)[::-1].hex().upper() + ':0050'
    try:
        rows = Path('/proc/net/tcp').read_text().splitlines()[1:]
        inodes = {'socket:[' + fields[9] + ']' for row in rows if len(fields := row.split()) >= 10
                  and fields[1] == target and fields[3] == '0A'}
        if inodes:
            for fd in (Path('/proc') / str(pid) / 'fd').iterdir():
                try:
                    if os.readlink(fd) in inodes:
                        return True
                except FileNotFoundError:
                    pass
    except OSError:
        pass
    return False


class Services:
    def __init__(self):
        self.active = {}
        self.draining = {}
        self.retry = {}

    def retire(self, name, now):
        self.retry.pop(name, None)
        entry = self.active.pop(name, None)
        if entry is not None:
            child = entry[0]
            if child.poll() is None:
                child.terminate()
                # HTTP and panel writes may restart Tracker or verify a rollback.
                deadline = 6 if name.startswith('mdns-') else 65
                self.draining[name] = (child, now + deadline)

    def reap(self, now):
        for name, (child, deadline) in list(self.draining.items()):
            if child.poll() is not None:
                del self.draining[name]
            elif now >= deadline:
                child.kill()
                child.wait()
                del self.draining[name]

    def ensure(self, name, args, now):
        entry = self.active.get(name)
        if args is None or (entry is not None and entry[1] != args):
            self.retire(name, now)
            entry = None
        if args is None or name in self.draining:
            return None
        if entry is not None:
            child, _, started = entry
            if child.poll() is None:
                return child
            del self.active[name]
            if now - started >= 60:
                self.retry.pop(name, None)
            self.failed(name, now)
        retry_at, delay = self.retry.get(name, (0, 0))
        if now < retry_at:
            return None
        try:
            # Keep the first diagnostic. Suppress repeated tracebacks when an import or bind keeps failing.
            child = subprocess.Popen([sys.executable, *args], stderr=subprocess.DEVNULL if delay else None)
        except OSError:
            self.failed(name, now)
            return None
        self.active[name] = (child, args, now)
        return child

    def failed(self, name, now):
        previous = self.retry.get(name, (0, 0))[1]
        delay = min(120, max(3, previous * 2))
        if previous == 0:
            print(f'Tracker settings {name} exited. Retrying.', file=sys.stderr, flush=True)
        self.retry[name] = now + delay, delay

    def step(self, wlan, ethernet, now):
        self.reap(now)
        self.ensure('panel', [str(HERE / 'tracker_fields.py')], now)
        for name, local in (('wlan0', wlan), ('eth0', ethernet)):
            args = [str(HERE / 'station_page.py'), '--interface', name, '--bind', str(local)] if local else None
            child = self.ensure(name, args, now)
            advertise = child is not None and listener_present(str(local.ip), child.pid)
            self.ensure('mdns-' + name, [__file__, '--announce', name, str(local.ip)] if advertise else None, now)

    def close(self):
        for name in list(self.active):
            self.retire(name, time.monotonic())
        while self.draining:
            self.reap(time.monotonic())
            if self.draining:
                time.sleep(.1)


def supervise():
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    services = Services()
    try:
        while not stop.is_set():
            services.step(ap_address(), ethernet_address(), time.monotonic())
            stop.wait(2)
    finally:
        services.close()


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--announce' and sys.argv[2] in ('eth0', 'wlan0'):
        announce(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 1:
        supervise()
    else:
        raise SystemExit('Invalid station supervisor arguments')
