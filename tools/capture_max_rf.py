#!/usr/bin/env python3
"""Bounded passive capture of an already-established MAX Ground TCP connection."""
import argparse
from hashlib import sha256
from pathlib import Path
import socket
import struct
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from ascent_rf_qos import MAX_19_2_17_GROUND_SHA256

UI_PORT = 2765
ETH_P_IP = 0x0800


def ground_payload(packet, source_port):
    if len(packet) < 40 or packet[0] >> 4 != 4 or packet[9] != socket.IPPROTO_TCP:
        return None
    ip_header = (packet[0] & 15) * 4
    total, = struct.unpack_from("!H", packet, 2)
    fragment, = struct.unpack_from("!H", packet, 6)
    if ip_header < 20 or not ip_header + 20 <= total <= len(packet) or fragment & 0x3FFF:
        return None
    if packet[12:20] != b"\x7f\x00\x00\x01" * 2:
        return None
    sport, dport, sequence = struct.unpack_from("!HHI", packet, ip_header)
    tcp_header = (packet[ip_header + 12] >> 4) * 4
    flags = packet[ip_header + 13]
    payload_start = ip_header + tcp_header
    if (sport != source_port or dport != UI_PORT or tcp_header < 20
            or not payload_start < total or flags & 0x07):
        return None
    return sequence, packet[payload_start:total]


def owns_connection(pid, source_port):
    """Confirm the exact loopback TCP tuple belongs to the pinned producer."""
    process = Path(f"/proc/{pid}")
    socket_ids = set()
    for entry in (process / "fd").iterdir():
        try:
            socket_ids.add(entry.readlink().name)
        except FileNotFoundError:
            continue
    for row in (process / "net/tcp").read_text().splitlines()[1:]:
        _, local, remote, state, *fields = row.split()
        if (local == f"0100007F:{source_port:04X}" and remote == f"0100007F:{UI_PORT:04X}"
                and state == "01" and f"socket:[{fields[5]}]" in socket_ids):
            return True
    return False


def capture(source_port, seconds):
    protocol = socket.htons(ETH_P_IP)
    with socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, protocol) as observer:
        observer.bind(("lo", ETH_P_IP))
        deadline = time.monotonic() + seconds
        origin = None
        while (remaining := deadline - time.monotonic()) > 0:
            observer.settimeout(remaining)
            try:
                packet, address = observer.recvfrom(65535)
            except TimeoutError:
                break
            now = time.time_ns()
            if address[2] != socket.PACKET_HOST:
                continue
            result = ground_payload(packet, source_port)
            if result is None:
                continue
            sequence, payload = result
            if origin is None:
                origin = sequence
            relative = (sequence - origin + 2**31) % 2**32 - 2**31
            whole, nanos = divmod(now, 10**9)
            print(f"{whole}.{nanos:09d}\t{relative}\t{payload.hex()}", flush=True)
        return origin is not None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground-pid", required=True, type=int)
    parser.add_argument("--source-port", required=True, type=int)
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()
    if args.ground_pid <= 0 or not 1 <= args.source_port <= 65535 or not 1 <= args.seconds <= 120:
        parser.error("Expected a positive PID, valid source port and a duration of 1–120 seconds")
    try:
        binary = Path(f"/proc/{args.ground_pid}/exe")
        with binary.open("rb") as source:
            digest = sha256(source.read()).hexdigest()
        if digest != MAX_19_2_17_GROUND_SHA256:
            parser.exit(1, "Unsupported running Ground producer\n")
        if not owns_connection(args.ground_pid, args.source_port):
            parser.exit(1, "Selected established loopback socket is not owned by Ground\n")
        if not capture(args.source_port, args.seconds):
            parser.exit(1, "No payload observed for the given loopback connection\n")
    except OSError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
