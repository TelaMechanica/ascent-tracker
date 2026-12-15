"""Receiver settings lifecycle fixtures with a changing access point and wired link."""
from ipaddress import IPv4Interface
from pathlib import Path
import unittest
from unittest.mock import patch

import station_supervisor as supervisor


class Child:
    def __init__(self, pid):
        self.pid = pid
        self.code = None
        self.terminated = False
        self.killed = False
        self.needs_drain = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        if not self.needs_drain:
            self.code = 0

    def kill(self):
        self.killed = True
        self.code = -9

    def wait(self):
        return self.code


class StationLifecycleTest(unittest.TestCase):
    wlan = IPv4Interface('192.168.0.1/24')
    eth = IPv4Interface('192.168.1.100/24')

    def setUp(self):
        self.services = supervisor.Services()
        self.started = []
        self.ready = set()
        def spawn(command, **kwargs):
            child = Child(len(self.started) + 1)
            self.started.append((child, command, kwargs))
            return child
        processes = patch.object(supervisor.subprocess, 'Popen', side_effect=spawn)
        processes.start()
        self.addCleanup(processes.stop)
        listener = patch.object(supervisor, 'listener_present', side_effect=lambda ip, pid: (ip, pid) in self.ready)
        listener.start()
        self.addCleanup(listener.stop)

    def child(self, name):
        return self.services.active[name][0]

    def both_up(self):
        self.services.step(self.wlan, self.eth, 1)
        for name, interface in (('wlan0', self.wlan), ('eth0', self.eth)):
            self.ready.add((str(interface.ip), self.child(name).pid))
        self.assertFalse(any(k.startswith('mdns-') for k in self.services.active))
        self.services.step(self.wlan, self.eth, 2)

    def test_announce_only_owned_pages_then_keep_wired_when_ap_goes_away(self):
        self.both_up()
        self.assertEqual(self.services.active['mdns-wlan0'][1][2:], ['wlan0', '192.168.0.1'])
        self.assertEqual(self.services.active['mdns-eth0'][1][2:], ['eth0', '192.168.1.100'])
        web, dns, eth = self.child('wlan0'), self.child('mdns-wlan0'), self.child('eth0')
        wired_dns = self.child('mdns-eth0')
        web.needs_drain = True
        self.services.step(None, self.eth, 3)
        self.assertTrue(web.terminated)
        self.assertFalse(web.killed)
        self.assertTrue(dns.terminated)
        self.services.step(None, self.eth, 4)
        self.assertIs(self.child('mdns-eth0'), wired_dns)
        self.assertFalse(wired_dns.terminated)
        self.assertIs(self.child('eth0'), eth)
        self.assertFalse(eth.terminated)
        web.code = 0
        self.services.step(None, None, 5)
        self.assertEqual(set(self.services.active), {'panel'})

    def test_lost_port_with_ap_still_running_withdraws_advertisement(self):
        self.both_up()
        wifi, wired = self.child('mdns-wlan0'), self.child('mdns-eth0')
        self.ready.clear()
        self.services.step(self.wlan, self.eth, 3)
        self.assertTrue(wifi.terminated)
        self.assertTrue(wired.terminated)
        self.assertFalse(any(k.startswith('mdns-') for k in self.services.active))

    def test_bad_page_is_delayed_and_retries_have_bounded_output(self):
        self.services.step(self.wlan, None, 1)
        self.child('wlan0').code = 1
        with patch('sys.stderr'):
            self.services.step(self.wlan, None, 2)
        self.services.step(self.wlan, None, 4)
        self.assertEqual(len(self.started), 2)
        self.services.step(self.wlan, None, 5)
        self.assertEqual(len(self.started), 3)
        self.assertEqual(self.started[-1][2]['stderr'], supervisor.subprocess.DEVNULL)
        self.child('wlan0').code = 1
        self.services.step(self.wlan, None, 6)
        self.services.step(self.wlan, None, 11)
        self.assertEqual(len(self.started), 3)
        self.services.step(self.wlan, None, 12)
        self.assertEqual(len(self.started), 4)

    def test_address_or_prefix_change_rebinds_only_affected_socket(self):
        self.both_up()
        eth, wlan = self.child('eth0'), self.child('wlan0')
        new = IPv4Interface('192.168.1.100/25')
        self.services.step(self.wlan, new, 3)
        self.services.step(self.wlan, new, 4)
        self.assertTrue(eth.terminated)
        self.assertNotEqual(self.child('eth0').pid, eth.pid)
        self.assertIn(str(new), self.services.active['eth0'][1])
        self.assertIs(self.child('wlan0'), wlan)

    def test_probe_checks_protected_ap_and_actual_wired_carrier(self):
        with (patch.object(Path, 'is_socket', return_value=True),
              patch.object(supervisor, 'CONTROLS', ('/fixture/control',)),
              patch.object(supervisor, 'interface_address', return_value=self.wlan) as address,
              patch.object(supervisor.subprocess, 'check_output',
                           side_effect=[b'state=ENABLED', b'wpa=0', b'state=ENABLED', b'wpa=2'])):
            self.assertIsNone(supervisor.ap_address())
            address.assert_not_called()
            self.assertEqual(supervisor.ap_address(), self.wlan)
            address.assert_called_once_with('wlan0')
        with (patch.object(Path, 'read_text', side_effect=['down', 'up']),
              patch.object(supervisor, 'interface_address', return_value=self.eth) as address):
            self.assertIsNone(supervisor.ethernet_address())
            address.assert_not_called()
            self.assertEqual(supervisor.ethernet_address(), self.eth)
            address.assert_called_once_with('eth0')
