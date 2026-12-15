"""Clock policy fixtures; no receiver, system clock, or physical RTC access."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timezone

import station_clock as clock


NOW = 1796515000
REQUEST = 48.25
BOOT = '01234567-0123-4567-89ab-0123456789ab'
RESET = clock.RESET + 50


class ClockPolicyTest(unittest.TestCase):
    def simulate(self, phone, samples, inspections, *, sleep_advance=False, apply_error=None):
        tick = [REQUEST]
        writes, checks = [], []
        def worker(program, action, epoch, boot):
            self.assertEqual((program, boot), ('approved', BOOT))
            if action == 'inspect':
                checks.append(epoch)
                return next(inspection)
            self.assertEqual(action, 'apply')
            writes.append(epoch)
            if apply_error:
                raise clock.Unavailable(apply_error)
            return True
        def sleep(seconds):
            self.assertTrue(sleep_advance)
            tick[0] += seconds
        inspection = iter(inspections)
        with (patch.object(clock.time, 'monotonic', side_effect=lambda: tick[0]),
              patch.object(clock.time, 'sleep', side_effect=sleep),
              patch.object(clock, 'inspect_or_apply', side_effect=worker),
              patch.object(clock, 'sample', side_effect=samples)):
            res = clock.synchronize('approved', BOOT, phone, REQUEST)
        return res, writes, checks

    def test_phone_agrees_with_healthy_receiver_skips_all_writes(self):
        res, writes, checks = self.simulate(NOW * 1000, [], [True])
        self.assertEqual((res['state'], res['source'], writes, checks), ('healthy', 'phone', [], [NOW]))

    def test_good_receiver_preserved_with_bad_future_or_absent_phone(self):
        for phone in ((NOW + 30000) * 1000, None, False, 10**20):
            with self.subTest(phone=phone):
                res, writes, _ = self.simulate(phone, [(NOW, NOW, NOW)], [False, True])
                self.assertEqual((res['state'], res['source'], writes), ('healthy', 'receiver', []))

    def test_all_reset_uses_current_phone_and_verifies_all_three(self):
        reset_year_00 = 946700000
        for bad_external in (None, reset_year_00):
            samples = [(RESET, RESET, bad_external)] * 2
            res, writes, checks = self.simulate(NOW * 1000 + 850, samples, [False, False, True])
            self.assertEqual((res['state'], res['source'], writes, checks), ('repaired', 'phone', [NOW], [NOW] * 3))

    def test_good_external_fallback_checks_advancement_before_using_it(self):
        for phone in ((NOW - 5) * 1000, None):
            res, writes, _ = self.simulate(phone, [(RESET, RESET, NOW), (RESET, RESET, NOW+1),
                                                  (RESET, RESET, NOW+1)], [False, False, True], sleep_advance=True)
            self.assertEqual((res['state'], res['source'], writes), ('repaired', 'receiver', [NOW+1]))
        for following in (NOW, NOW-1, None, NOW+30):
            res, writes, _ = self.simulate(None, [(RESET, RESET, NOW), (RESET, RESET, following)], [False],
                                          sleep_advance=True)
            self.assertEqual((res['state'], writes), ('uncertain', []))
        res, writes, _ = self.simulate((NOW - 6) * 1000, [(RESET, RESET, NOW)], [False])
        self.assertEqual((res['state'], res['reason'], writes), ('uncertain', 'clock_disagreement', []))

    def test_ambiguous_clocks_and_unknown_old_date_are_preserved(self):
        for clocks in ((NOW, NOW, NOW-6), (NOW-120, RESET, None), (1700000000, RESET, None)):
            res, writes, _ = self.simulate(NOW * 1000, [clocks], [False])
            self.assertEqual((res['reason'], writes), ('clock_disagreement', []))
        res, writes, _ = self.simulate(None, [(RESET, RESET, None)], [False])
        self.assertEqual((res['reason'], writes), ('reference_invalid', []))

    def test_guard_rechecks_if_another_commissioner_supplied_time(self):
        res, writes, _ = self.simulate(NOW * 1000, [(RESET, RESET, None), (NOW+40, NOW+40, NOW+40)],
                                      [False, False])
        self.assertEqual((res['reason'], writes), ('clock_disagreement', []))

    def test_failed_apply_or_inconsistent_fresh_readback_never_reports_repair(self):
        for inv, failure in (([False, False], 'clock_unavailable'), ([False, False, False], None)):
            res, writes, _ = self.simulate(NOW * 1000, [(RESET, RESET, None)] * 2, inv, apply_error=failure)
            self.assertEqual((res['state'], res['reason'], writes), ('uncertain', 'readback_unconfirmed', [NOW]))

    def test_calendar_decodes_fixed_utc8_and_rejects_invalid_registers(self):
        # 00:01 on 2027-01-01 in the stock calendar is the previous UTC date.
        raw = ['0x80','0x00','0x19','0x01','0x00','0x01','0x05','0x01','0x27']
        expected = datetime(2026,12,31,16,1,19,tzinfo=timezone.utc).timestamp()
        self.assertEqual(clock.external_epoch(raw), expected)
        self.assertIsNone(clock.external_epoch(raw[:2]+['0x99']+raw[3:]))
        for malformed in (['0xa0']+raw[1:], raw[:3]+['0x6a']+raw[4:], raw[:5]+['0x35']+raw[6:], raw[:-1]):
            with self.subTest(malformed=malformed), self.assertRaises(clock.Unavailable):
                clock.external_epoch(malformed)

    def test_monotonic_staleness_and_future_receipt(self):
        with patch.object(clock.time, 'monotonic', return_value=80.25):
            self.assertEqual(clock.projected(NOW, 78.6), NOW+1)
            for received in (45, 90):
                self.assertEqual(clock.sync_clock(NOW*1000, received)['reason'], 'reference_stale')

    def test_exact_worker_and_installed_hook_are_required(self):
        self.assertEqual(hashlib.sha256(clock.WORKER.read_bytes()).hexdigest(), clock.WORKER_SHA)
        with tempfile.TemporaryDirectory() as tmp:
            absent = Path(tmp) / 'missing'
            with patch.object(clock, 'HOOK', absent):
                self.assertEqual(clock.sync_clock(NOW*1000, clock.time.monotonic())['reason'], 'not_commissioned')
            altered = Path(tmp) / 'altered'
            altered.write_bytes(b'other')
            with patch.object(clock, 'WORKER', altered):
                self.assertEqual(clock.sync_clock(NOW*1000, clock.time.monotonic())['reason'], 'profile_unavailable')

    def test_worker_is_called_with_prior_hook_path_and_no_hook_stdin(self):
        program = clock.WORKER.read_text()
        for reply, expected in [('MAX_RTC_INSPECT system=yes pmic=yes external=yes hook=yes', True),
                                ('MAX_RTC_INSPECT system=yes pmic=yes external=no hook=yes', False)]:
            with patch.object(clock.subprocess, 'run', return_value=Mock(returncode=0, stdout=reply)) as execute:
                self.assertEqual(clock.inspect_or_apply(program, 'inspect', NOW, BOOT), expected)
                args = execute.call_args.args[0]
                self.assertEqual(args[2:], [program, 'station-clock', 'inspect', str(NOW), BOOT, str(clock.HOOK)])
                self.assertEqual(execute.call_args.kwargs['stdin'], subprocess.DEVNULL)
        with patch.object(clock.subprocess, 'run', return_value=Mock(returncode=0,
                          stdout='MAX_RTC_INSPECT system=no pmic=no external=no hook=no')):
            with self.assertRaisesRegex(clock.Unavailable, 'not_commissioned'):
                clock.inspect_or_apply(program, 'inspect', NOW, BOOT)
        with patch.object(clock.subprocess, 'run', return_value=Mock(returncode=1, stdout='MAX_RTC_FIRMWARE')):
            with self.assertRaisesRegex(clock.Unavailable, 'profile_unavailable'):
                clock.inspect_or_apply(program, 'inspect', NOW, BOOT)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'flock is Linux-only')
    def test_competing_process_holds_hook_lock(self):
        import fcntl, os
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            hook = Path(tmp) / 'hook'
            hook.write_bytes(b'previously checked')
            with hook.open('rb') as held:
                fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                info=SimpleNamespace(st_mode=0o100755, st_uid=0, st_size=hook.stat().st_size)
                with (patch.object(clock, 'HOOK', hook),
                      patch.object(clock, 'HOOK_SHA', hashlib.sha256(hook.read_bytes()).hexdigest()),
                      patch.object(os, 'fstat', return_value=info)):
                    self.assertEqual(clock.sync_clock(NOW*1000, clock.time.monotonic())['reason'], 'busy')
