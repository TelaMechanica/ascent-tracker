#!/usr/bin/env python3
"""Take one diagnostic observation from the pinned MAX VRX Ground process."""
import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from ascent_rf_qos import MAX_19_2_17_GROUND_SHA256
from max_rf_rpc import GROUND_PORT, MAX_19_2_17_DAEMON_SHA256, capture_observation


def owns_listener(process):
    sockets = set()
    for entry in (process / "fd").iterdir():
        try:
            sockets.add(entry.readlink().name)
        except FileNotFoundError:
            continue
    for row in (process / "net/tcp").read_text().splitlines()[1:]:
        _, local, _, state, *fields = row.split()
        addr, port = local.split(":")
        if (addr in ("0100007F", "00000000") and int(port, 16) == GROUND_PORT
                and state == "0A" and f"socket:[{fields[5]}]" in sockets):
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground-pid", type=int, required=True)
    parser.add_argument("--rpc-pid", type=int, required=True)
    args = parser.parse_args()
    if args.ground_pid <= 0 or args.rpc_pid <= 0:
        parser.error("Expected positive Ground and RPC daemon PIDs")
    try:
        process = Path(f"/proc/{args.ground_pid}")
        binary = (process / "exe").read_bytes()
        if sha256(binary).hexdigest() != MAX_19_2_17_GROUND_SHA256:
            raise ValueError("Unsupported Ground executable")
        rpc_process = Path(f"/proc/{args.rpc_pid}")
        rpc_binary = (rpc_process / "exe").read_bytes()
        if sha256(rpc_binary).hexdigest() != MAX_19_2_17_DAEMON_SHA256:
            raise ValueError("Unsupported RPC daemon executable")
        if not owns_listener(rpc_process):
            raise ValueError("Pinned RPC daemon does not own the expected listener")
        observation = capture_observation()
        print(json.dumps(observation, default=asdict))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
