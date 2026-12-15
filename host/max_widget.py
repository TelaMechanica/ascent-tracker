"""Mirror the selected MAX's Tracker status over an authenticated USB SSH connection."""

import argparse
import json
from hashlib import sha256
from pathlib import Path
import subprocess
import time

from widget_status import CLOCK_STATE, SCHEMA

CLOCK_FLOOR = 1767225600
STATUS = "exec cat /tmp/ascent-tracker/status.json"
BUNDLE = Path(__file__).resolve().parents[1]


def install_max(ssh):
    manifest = json.loads((BUNDLE / "tracker-bundle.json").read_text(encoding="utf-8"))
    payload = "receiver/tracker-max-payload.tgz"
    installer = "receiver/install-max.sh"
    script = (BUNDLE / installer).read_bytes()
    data = (BUNDLE / payload).read_bytes()
    if any(sha256(blob).hexdigest() != manifest["files"][name]
           for name, blob in ((installer, script), (payload, data))):
        raise ValueError("The MAX install files do not match the bundle manifest.")
    subprocess.run([*ssh, script.decode("utf-8")], input=data, check=True)


def receiver_command(clock_sync, epoch):
    repair = ""
    if clock_sync and epoch >= CLOCK_FLOOR:
        repair = f"""
    hook=/etc/init.d/S99ztracker
    if [ -x "$hook" ] && busybox date -u -s @{epoch} >/dev/null; then
        busybox hwclock -w -u || true
        "$hook" start >/dev/null || true
    fi
"""
    return f"""
set -e
if [ "$(date -u +%s)" -lt {CLOCK_FLOOR} ]; then
    {repair}
    if [ "$(date -u +%s)" -lt {CLOCK_FLOOR} ]; then
        printf '%s\\n' '{{"schema":"{CLOCK_STATE}"}}'
        exit 0
    fi
fi
{STATUS}
"""


def normalize_status(status, *, now):
    document = json.loads(status)
    if not isinstance(document, dict):
        return None
    if document.get("schema") == CLOCK_STATE:
        return json.dumps({"schema": CLOCK_STATE, "observed_at": now}).encode()
    if document.get("schema") == SCHEMA:
        return status
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="append", type=Path)
    mode.add_argument("--install-max", action="store_true")
    parser.add_argument("--clock-sync", action="store_true")
    parser.add_argument("ssh", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    ssh = args.ssh[1:] if args.ssh[:1] == ["--"] else args.ssh
    if not ssh:
        parser.error("supply a pinned SSH command to the selected MAX")
    if args.install_max:
        if args.clock_sync:
            parser.error("--clock-sync requires --status")
        try:
            install_max(ssh)
        except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
            parser.exit(1, f"{exc}\n")
        return
    while True:
        try:
            status = subprocess.check_output(
                [*ssh, receiver_command(args.clock_sync, int(time.time()))],
                stderr=subprocess.DEVNULL,
                timeout=6,
            )
            status = normalize_status(status, now=time.time())
            if status is not None:
                for target in args.status:
                    pending = target.with_suffix(".mirror-tmp")
                    pending.write_bytes(status)
                    pending.replace(target)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(1)


if __name__ == "__main__":
    main()
