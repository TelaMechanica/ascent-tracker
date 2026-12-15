#!/usr/bin/env python3
"""Decode reassembled MAX Ground IPC frames to JSON Lines without a hardware connection."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from ascent_rf_qos import iter_capture, iter_timed_capture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="Ground-to-UI TCP stream starting at a frame boundary")
    parser.add_argument("--ground-sha256", required=True, help="SHA-256 of the capture's producer ELF")
    parser.add_argument("--timed-tsv", action="store_true",
                        help="Read timestamp, TCP sequence and payload fields from one direction")
    parser.add_argument("--trim-edges", action="store_true",
                        help="Allow partial IPC frames at the edges of a timed capture")
    args = parser.parse_args()
    if args.trim_edges and not args.timed_tsv:
        parser.error("--trim-edges requires --timed-tsv")
    options = {"trim_edges": args.trim_edges} if args.timed_tsv else {}
    decode, mode = (iter_timed_capture, "r") if args.timed_tsv else (iter_capture, "rb")
    try:
        with args.capture.open(mode) as source:
            for index, observation in enumerate(decode(source, ground_sha256=args.ground_sha256, **options)):
                print(json.dumps(dict(record_index=index, **observation)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
