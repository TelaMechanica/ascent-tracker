"""Run the actual settings installer with its receiver paths redirected into a fixture."""
import hashlib
import io
import os
from pathlib import Path
import re
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest

SOURCE = Path(__file__).resolve().parents[1]
MODEL = 'Ascent_VRX_max_WF'
FIRMWARE = 'Ascent_VRX_Max_19_2_17'
VENDOR = '3168957c0e259f4fe6ccc68c0752bef431c4a5e79e123252966bf0014ba71db0'


class StationInstallTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ('bin', 'etc/init.d', 'usr/sbin', 'sys/class/rtc/rtc0', 'dev', 'usrdata/ascent/widgets/tracker/python/bin',
                     'proc/19', 'proc/device-tree/aliases', 'proc/device-tree/i2c@fdd40000/pmic@20',
                     'proc/device-tree/i2c@fe5a0000/rtc@51'):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.base = self.root / 'usrdata/ascent/widgets/tracker'
        self.init = self.root / 'etc/init.d'
        self.rtc = self.init / 'S99y-ascent-rtc'
        self.producer = SOURCE / 'receiver/S99y-ascent-rtc'
        self.write_script(self.base / 'python/bin/python3.11', 'exit 0')
        self.write_script(self.base / 'S99ztracker', 'exit 0')
        (self.init / 'S99ztracker').symlink_to(self.base / 'S99ztracker')
        for name in ('rtc0', 'i2c-1'):
            (self.root / 'dev' / name).symlink_to('/dev/null')
        for name, data in {
            'proc/device-tree/model': b'pro-rk3568\0',
            'proc/device-tree/aliases/i2c1': b'/i2c@fe5a0000\0',
            'proc/device-tree/i2c@fdd40000/pmic@20/compatible': b'rockchip,rk817\0',
            'proc/device-tree/i2c@fe5a0000/rtc@51/compatible': b'rtc,hym8563\0',
            'proc/device-tree/i2c@fe5a0000/rtc@51/status': b'disabled\0',
            'sys/class/rtc/rtc0/name': b'rk808-rtc rk808-rtc.0\n',
        }.items():
            (self.root / name).write_bytes(data)
        self.write_script(self.root / 'usr/sbin/i2ctransfer', 'touch "$FIX/clock-called"; exit 1')
        stubs = {
            'id': 'echo 0', 'uname': 'echo aarch64', 'pidof': 'echo 19', 'sync': 'exit 0', 'sleep': 'exit 0',
            'sha256sum': 'case "$1" in */proc/19/exe) echo "$VENDOR  $1";; *) exec /usr/bin/sha256sum "$@";; esac',
            # The MAX has ls -ldn and awk; its BusyBox image omits stat.
            'stat': 'exit 127',
            'ls': 'owner=0; [ "${BAD_READBACK:-}" != yes ] || owner=1; '
                  "/bin/ls \"$@\" | /usr/bin/awk -v uid=\"$owner\" '{$3=uid; print}'",
            'busybox': 'touch "$FIX/clock-called"; exit 1', 'date': 'touch "$FIX/clock-called"; exit 1',
        }
        for name, script in stubs.items():
            self.write_script(self.root / 'bin' / name, script)
        self.env = dict(os.environ, PATH=str(self.root / 'bin') + ':' + os.environ['PATH'],
                        FIX=str(self.root), VENDOR=VENDOR)
        program = (SOURCE / 'receiver/install-station-settings.sh').read_text()
        program = re.sub(r'(?<![\w/])/(?:usrdata/|etc/init\.d|proc/|sys/|dev/rtc0|dev/i2c-1|usr/sbin/i2ctransfer)',
                         lambda match: str(self.root) + match.group(), program)
        self.installer = self.root / 'install.sh'
        self.installer.write_text(program)

    @staticmethod
    def write_script(path, content):
        path.write_text('#!/bin/sh\n' + content + '\n')
        path.chmod(0o755)

    def archive(self, version='good'):
        service = f'''#!/bin/sh
case "$1" in
    start) echo {version} > "$FIX/running";;
    status) [ "{version}" != broken ] && [ -f "$FIX/running" ] && [ "$(cat "$FIX/running")" = {version} ];;
    stop) rm -f "$FIX/running";;
esac
'''
        files = {'receiver/S99ztracker-settings': service.encode(), 'receiver/S99y-ascent-rtc': self.producer.read_bytes()}
        files['SHA256SUMS'] = ''.join(f'{hashlib.sha256(v).hexdigest()}  {k}\n' for k, v in files.items()).encode()
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w:gz') as tar:
            for name, blob in files.items():
                member = tarfile.TarInfo(name)
                member.mode = 0o755
                member.size = len(blob)
                tar.addfile(member, io.BytesIO(blob))
        return out.getvalue()

    def install(self, archive, *profile, **env):
        run = subprocess.run(['sh', self.installer, hashlib.sha256(archive).hexdigest(), *profile],
                             input=archive, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
                             env={**self.env, **env})
        self.assertFalse((self.root / 'clock-called').exists(), 'installation must never change or sample live clocks')
        return run

    def test_supported_missing_hook_is_installed_and_verified_without_clock_operations(self):
        archive = self.archive()
        result = self.install(archive, MODEL, FIRMWARE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'RTC startup hook installed and verified', result.stdout)
        self.assertEqual(self.rtc.read_bytes(), self.producer.read_bytes())
        self.assertEqual(self.rtc.stat().st_mode & 0o777, 0o755)
        ino = self.rtc.stat().st_ino
        result = self.install(archive)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b'already verified', result.stdout)
        self.assertEqual(self.rtc.stat().st_ino, ino)

    def test_reinstall_can_bootstrap_when_verified_identity_becomes_available(self):
        archive = self.archive()
        self.assertEqual(self.install(archive).returncode, 0)
        self.assertFalse(self.rtc.exists())
        current_inode = (self.base / 'station-settings/current').lstat().st_ino
        result = self.install(archive, MODEL, FIRMWARE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.rtc.exists())
        self.assertEqual(current_inode, (self.base / 'station-settings/current').lstat().st_ino)

    def test_unsupported_model_firmware_vendor_and_tree_skip_only_rtc(self):
        archive = self.archive()
        for model, fw, vendor in (('Ascent_VRX_max_HF', FIRMWARE, VENDOR),
                                  (MODEL, 'Ascent_VRX_Max_19_2_14', VENDOR), (MODEL, FIRMWARE, '0' * 64)):
            with self.subTest(model=model, fw=fw, vendor=vendor):
                result = self.install(archive, model, fw, VENDOR=vendor)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.rtc.exists())
                self.assertEqual((self.root / 'running').read_text().strip(), 'good')
        (self.root / 'proc/device-tree/i2c@fe5a0000/rtc@51/status').write_bytes(b'okay\0')
        result = self.install(archive, MODEL, FIRMWARE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.rtc.exists())

    def test_unknown_hook_and_broken_symlink_remain_untouched(self):
        archive = self.archive()
        self.rtc.write_bytes(b'operator hook\n')
        ino = self.rtc.stat().st_ino
        result = self.install(archive, MODEL, FIRMWARE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'unrecognized', result.stdout)
        self.assertEqual(self.rtc.stat().st_ino, ino)
        self.assertEqual(self.rtc.read_bytes(), b'operator hook\n')
        self.rtc.unlink()
        self.rtc.symlink_to('other-hook')
        result = self.install(archive, MODEL, FIRMWARE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(self.rtc), 'other-hook')

    def test_failed_service_rollback_and_failed_rtc_readback(self):
        good = self.archive()
        self.assertEqual(self.install(good).returncode, 0)
        old = os.readlink(self.base / 'station-settings/current')
        result = self.install(self.archive('broken'), MODEL, FIRMWARE)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.rtc.exists())
        self.assertEqual(os.readlink(self.base / 'station-settings/current'), old)
        self.assertEqual((self.root / 'running').read_text().strip(), 'good')
        result = self.install(good, MODEL, FIRMWARE, BAD_READBACK='yes')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'RTC bootstrap readback failed', result.stdout)
        self.assertFalse(self.rtc.exists())
        self.assertEqual((self.root / 'running').read_text().strip(), 'good')
