"""Check the commissioned MAX WF clock against a fresh local client's UTC."""
from datetime import datetime, timedelta, timezone
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import time


WORKER = Path(__file__).with_name('rtc') / 'commission.sh'
WORKER_SHA = 'b3f8376d7da715c6fc399e2367caf5ac43da63d8ba2afea8cff31ba31c116e8a'
HOOK = Path('/etc/init.d/S99y-ascent-rtc')
HOOK_SHA = 'ee7851f3997c1e868ff8ba7e942d293e438c3289b1c7853a1d36ada0fba4f753'
BOOT = Path('/proc/sys/kernel/random/boot_id')
PMIC = Path('/sys/class/rtc/rtc0/since_epoch')
LOW = 1767225600          # Commissioning support starts on 2026-01-01.
HIGH = 2145916800         # Exclusive 2038-01-01 bound from the verified worker.
MAX_AGE = 30             # Same monotonic limit used by commissioning.
SKEW = 5
RESET = 1501837200       # RK817 cold reset: August 4, 2017 at 09:00 UTC.
INSPECT = re.compile(r'MAX_RTC_INSPECT system=(yes|no) pmic=(yes|no) external=(yes|no) hook=(yes|no)')
UTC8 = timezone(timedelta(hours=8))


class Unavailable(Exception):
    pass


def result(state, source, reason):
    return dict(state=state, source=source, reason=reason)


def plausible(epoch):
    return epoch is not None and LOW <= epoch < HIGH


def projected(epoch, acquired):
    elapsed = time.monotonic() - acquired
    if not 0 <= elapsed <= MAX_AGE:
        raise Unavailable('reference_stale')
    return int(epoch + elapsed)


def inspect_or_apply(program, action, epoch, boot):
    if not plausible(epoch):
        raise Unavailable('reference_invalid')
    # Use the existing hook as the required payload: if absent, commissioning
    # refuses before the first clock write. Never provide an installable hook.
    call = subprocess.run(['/bin/sh', '-c', program, 'station-clock', action, str(epoch), boot, str(HOOK)],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=12, text=True)
    reply = call.stdout.strip()
    if call.returncode:
        if reply in ('MAX_RTC_UNKNOWN_HOOK', 'MAX_RTC_HOOK_PERMISSIONS', 'MAX_RTC_PAYLOAD'):
            raise Unavailable('not_commissioned')
        if reply in ('MAX_RTC_FIRMWARE', 'MAX_RTC_PROFILE'):
            raise Unavailable('profile_unavailable')
        raise Unavailable('clock_unavailable')
    if action == 'apply':
        if reply != 'MAX_RTC_VERIFIED':
            raise Unavailable('readback_unconfirmed')
        return True
    match = INSPECT.fullmatch(reply)
    if not match:
        raise Unavailable('clock_unavailable')
    if match[4] != 'yes':
        raise Unavailable('not_commissioned')
    return all(flag == 'yes' for flag in match.groups()[:3])


def external_epoch(registers):
    if len(registers) != 9 or any(not re.fullmatch(r'0x[0-9a-fA-F]{2}', byte) for byte in registers):
        raise Unavailable('clock_unavailable')
    control, _, second, minute, hour, day, weekday, month, year = (int(x, 16) for x in registers)
    if control & 0x20:
        raise Unavailable('clock_unavailable')
    if second & 0x80:       # Voltage-low bit invalidates the retained external date.
        return None

    def bcd(byte):
        hi, lo = divmod(byte, 16)
        if hi > 9 or lo > 9:
            raise Unavailable('clock_unavailable')
        return hi * 10 + lo

    if weekday & 7 == 7:
        raise Unavailable('clock_unavailable')
    try:
        stamp = datetime(2000 + bcd(year), bcd(month & 31), bcd(day & 63), bcd(hour & 63),
                         bcd(minute & 127), bcd(second & 127), tzinfo=UTC8)
    except ValueError:
        raise Unavailable('clock_unavailable') from None
    return int(stamp.timestamp())


def sample():
    # The exact commissioning worker first checked the live vendor executable,
    # driver, hook, seed file and bus. Recheck bus ownership at this extra read.
    if Path('/sys/bus/i2c/devices/1-0051/driver').is_symlink():
        raise Unavailable('clock_unavailable')
    for fd in Path('/proc').glob('[0-9]*/fd/*'):
        try:
            if os.readlink(fd) == '/dev/i2c-1':
                raise Unavailable('clock_unavailable')
        except FileNotFoundError:
            continue
    raw = subprocess.check_output(['/usr/sbin/i2ctransfer', '-y', '1', 'w1@0x51', '0x00', 'r9'],
                                  stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, timeout=3)
    pmic = PMIC.read_text().strip()
    if not re.fullmatch('[0-9]{1,12}', pmic):
        raise Unavailable('clock_unavailable')
    return (int(time.time()), int(pmic), external_epoch(raw.split()))


def known_reset(epoch):
    # The previously observed external calendar had a running year-00 date.
    # The stock application may hand that calendar to Linux on boot.
    return (epoch is None or RESET <= epoch < RESET + 86400
            or 946656000 <= epoch < 978278400)  # Calendar year 2000 in UTC+8.


def decide(clocks, phone):
    linux, pmic, external = clocks
    if any(not plausible(epoch) and not known_reset(epoch) for epoch in clocks):
        return None, 'none', 'clock_disagreement'
    valid = [epoch for epoch in clocks if plausible(epoch)]
    if valid and max(valid) - min(valid) > SKEW:
        return None, 'none', 'clock_disagreement'
    if plausible(external):
        if (not plausible(linux) and not plausible(pmic) and phone is not None
                and abs(external - phone) > SKEW):
            return None, 'none', 'clock_disagreement'
        # A retained calendar may recover the two reset clocks without a client.
        return external, 'receiver', 'receiver_reference'
    if phone is None:
        return None, 'none', 'reference_invalid'
    if any(abs(epoch - phone) > SKEW for epoch in valid):
        return None, 'none', 'clock_disagreement'
    return phone, 'phone', 'reset_recovered'


def synchronize(program, boot, phone_epoch_ms, received):
    usable_phone = type(phone_epoch_ms) is int and LOW * 1000 <= phone_epoch_ms < HIGH * 1000
    phone = phone_epoch_ms / 1000 if usable_phone else None
    def client_now():
        return projected(phone, received) if phone is not None else None

    # Fast read-only path: all three clocks and commissioned hook already agree.
    initial = client_now()
    probe = initial if initial is not None else LOW
    if inspect_or_apply(program, 'inspect', probe, boot) and initial is not None:
        return result('healthy', 'phone', 'clocks_agree')
    clocks = sample()
    acquired = time.monotonic()
    ref, source, why = decide(clocks, client_now())
    if ref is None:
        state = 'uncertain' if why == 'clock_disagreement' else 'unavailable'
        return result(state, source, why)
    if source == 'receiver':
        # The advancing low-voltage-clear external calendar was verified to
        # survive cold power loss on this profile. A single plausible reading
        # alone can't establish that it is ticking when it is the only source.
        if not any(plausible(c) for c in clocks[:2]):
            time.sleep(1.1)
            again = sample()
            advanced = time.monotonic()
            if (again[2] is None or not 1 <= again[2] - ref <= advanced - acquired + 1
                    or decide(again, client_now())[1] != 'receiver'):
                return result('uncertain', 'none', 'clock_disagreement')
            ref, acquired = again[2], advanced

    def current():
        # Expire the request itself even if a retained reference was sampled later.
        projected(0, received)
        return projected(ref, acquired)

    if inspect_or_apply(program, 'inspect', current(), boot):
        return result('healthy', source, 'receiver_reference' if source == 'receiver' else 'clocks_agree')
    # Revalidate before writing if the approved desktop commissioner or stock
    # boot handoff changed a clock in the meantime. Preserve newly valid clocks.
    fresh = sample()
    chosen, _, reason = decide(fresh, client_now())
    if chosen is None or abs(chosen - current()) > SKEW:
        return result('uncertain', 'none', 'clock_disagreement')
    epoch = current()
    try:
        inspect_or_apply(program, 'apply', epoch, boot)
        if not inspect_or_apply(program, 'inspect', current(), boot):
            raise Unavailable('readback_unconfirmed')
    except (Unavailable, OSError, subprocess.SubprocessError):
        return result('uncertain', source, 'readback_unconfirmed')
    return result('repaired', source, why)


def sync_clock(phone_epoch_ms, received_monotonic):
    """Use a freshly received browser UTC sample or the MAX's retained calendar."""
    import fcntl
    if (type(received_monotonic) not in (int, float) or abs(received_monotonic) > 2**53
            or not math.isfinite(received_monotonic)):
        return result('unavailable', 'none', 'reference_invalid')
    try:
        projected(0, received_monotonic)
        program = WORKER.read_bytes()
        if hashlib.sha256(program).hexdigest() != WORKER_SHA:
            raise Unavailable('profile_unavailable')
        try:
            fd = os.open(HOOK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise Unavailable('not_commissioned') from None
        with os.fdopen(fd, 'rb') as hook:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o755
                    or info.st_size > 8192 or hashlib.sha256(hook.read()).hexdigest() != HOOK_SHA):
                raise Unavailable('not_commissioned')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Unavailable('busy') from None
            boot = BOOT.read_text().strip()
            if not re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot):
                raise Unavailable('clock_unavailable')
            return synchronize(program.decode('ascii'), boot, phone_epoch_ms, received_monotonic)
    except Unavailable as exc:
        return result('unavailable', 'none', str(exc))
    except (OSError, subprocess.SubprocessError):
        return result('unavailable', 'none', 'clock_unavailable')
