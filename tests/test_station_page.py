"""Exercise the receiver settings form over loopback with fixture receiver state."""
from contextlib import closing
from html.parser import HTMLParser
from http.client import HTTPConnection
from ipaddress import IPv4Network
import json
from pathlib import Path
import shutil
import subprocess
from threading import Thread
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from station_page import CLOCK_WINDOW_SECONDS, Failure, SCRIPT, StationServer


class Form(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input':
            self.fields[attrs['name']] = attrs['value']


class StationPageTest(unittest.TestCase):
    def setUp(self):
        self.state = dict(home_msl_m=0.0, active_home_msl_m=0.0, running=True, revision='a' * 64)
        self.read = Mock(side_effect=lambda: self.state.copy())
        self.save = Mock(side_effect=self.apply)
        self.server = StationServer('127.0.0.1', 0, interface='lo', read=self.read, save=self.save)
        thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.host = f'tracker.local:{self.server.server_port}'

    def apply(self, value, revision):
        if revision != self.state['revision']:
            raise Failure('TRACKER_HOME_CHANGED')
        self.state.update(home_msl_m=value, active_home_msl_m=value if self.state['running'] else None,
                          revision='b' * 64)
        return self.state.copy()

    def fetch(self, method='GET', path='/', *, body=None, **headers):
        with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)) as conn:
            conn.request(method, path, body, {'Host': self.host, **headers})
            response = conn.getresponse()
            return response.status, response.read().decode()

    def form(self, **headers):
        status, page = self.fetch(**headers)
        self.assertEqual(status, 200)
        self.assertIn('Station elevation (m MSL)', page)
        return Form(page).fields

    def submit(self, fields, **headers):
        return self.fetch('POST', body=urlencode(fields), **{
            'Origin': 'http://' + self.host, 'Content-Type': 'application/x-www-form-urlencoded', **headers})

    def test_zero_and_negative_fractional_elevation(self):
        fields = self.form()
        self.assertEqual(fields['home'], '0')
        fields['home'] = '-2.75'
        status, page = self.submit(fields)
        self.assertEqual(status, 200)
        self.assertIn('verified in the running Tracker', page)
        self.assertIn('name="home"', page)
        self.assertEqual(Form(page).fields['home'], '-2.75')
        self.save.assert_called_once_with(-2.75, 'a' * 64)

    def test_branded_page_uses_only_the_approved_local_art(self):
        status, page = self.fetch()
        self.assertEqual(status, 200)
        self.assertIn('aria-label="ASCENT CONTROL+">ASCENT<span>CONTROL+</span>', page)
        self.assertNotIn('src="/ascent-control-plus.png"', page)
        self.assertNotIn('class="character"', page)
        self.assertIn('>TRACKER</div>', page)
        assets = Path(__file__).resolve().parents[1] / 'host' / 'station_assets'
        for name in ('ascent-control-plus.png',):
            with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)) as conn:
                conn.request('GET', '/' + name, headers={'Host': self.host})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader('Content-Type'), 'image/png')
                self.assertIn("img-src 'self'", response.getheader('Content-Security-Policy'))
                self.assertEqual(response.read(), (assets / name).read_bytes())
        self.assertEqual(self.fetch(path='/station_assets/../station_msl.py')[0], 404)
        self.save.assert_not_called()

    def test_unconfigured_stopped_tracker(self):
        self.state.update(home_msl_m=None, active_home_msl_m=None, running=False)
        fields = self.form()
        self.assertEqual(fields['home'], '')
        status, page = self.submit({**fields, 'home': '0'})
        self.assertEqual(status, 200)
        self.assertIn('Elevation saved on the receiver. Tracker is stopped.', page)
        self.assertNotIn('verified in the running Tracker', page)

    def test_saved_and_active_mismatch_is_visible(self):
        self.state['active_home_msl_m'] = -30.125
        status, page = self.fetch()
        self.assertEqual(status, 200)
        self.assertIn('<dt>Saved on receiver</dt><dd>0 m</dd>', page)
        self.assertIn('<dt>In use by Tracker</dt><dd>-30.125 m</dd>', page)
        fields = Form(page).fields
        self.save.side_effect = lambda *_: self.state.copy()
        status, page = self.submit(fields)
        self.assertEqual(status, 503)
        self.assertNotIn('verified in the running Tracker', page)

    def test_stale_form_conflict_displays_new_values(self):
        fields = self.form()
        self.state.update(revision='c' * 64, home_msl_m=31.2, active_home_msl_m=31.2)
        status, page = self.submit({**fields, 'home': '45'})
        self.assertEqual(status, 409)
        self.assertIn('Review the current values', page)
        self.assertEqual(Form(page).fields['home'], '31.2')

    def test_rejects_foreign_authority_origin_and_token(self):
        fields = self.form()
        ip_host = f'127.0.0.1:{self.server.server_port}'
        self.assertEqual(self.fetch(Host='foreign.example')[0], 403)
        self.assertEqual(self.submit(fields, Origin='http://foreign.example')[0], 403)
        self.assertEqual(self.submit(fields, **{'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertEqual(self.submit(fields, Host=ip_host, Origin='http://' + ip_host)[0], 403)
        self.assertEqual(self.submit({**fields, 'token': 'invalid'})[0], 403)
        self.assertEqual(self.submit({**fields, 'revision': 'c' * 64})[0], 403)
        self.save.assert_not_called()
        self.assertEqual(self.form(Host=ip_host)['home'], '0')

    def test_phone_missing_or_null_origin_requires_a_current_signed_form(self):
        headers = {'Content-Type': 'application/x-www-form-urlencoded'}
        for origin in ({}, {'Origin': 'null'}):
            with self.subTest(origin=origin):
                fields = self.form()
                status, _ = self.fetch('POST', body=urlencode(fields), **headers, **origin)
                self.assertEqual(status, 200)
                fields['token'] = 'stale'
                status, page = self.fetch('POST', body=urlencode(fields), **headers, **origin)
                self.assertEqual(status, 403)
                self.assertIn('Open the current form', page)
        fields = self.form()
        status, _ = self.submit(fields, Origin='null', **{'Sec-Fetch-Site': 'cross-site'})
        self.assertEqual(status, 403)

    def test_invalid_inputs_never_reach_setter(self):
        fields = self.form()
        for value in ('', 'NaN', '-Infinity', '100000.01', '-100001', 'abc'):
            with self.subTest(value=value):
                self.assertEqual(self.submit({**fields, 'home': value})[0], 400)
        self.assertEqual(self.submit({**fields, 'extra': '1'})[0], 400)
        self.assertEqual(self.submit(list(fields.items()) + [('home', '2')])[0], 400)
        self.assertEqual(self.submit(fields, **{'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.fetch('GET', '/station.css')[0], 200)
        self.assertEqual(self.fetch('GET', '/station.js')[0], 200)
        self.save.assert_not_called()

    def test_unverified_read_has_no_save_action_and_rollback_has_no_success_message(self):
        fields = self.form()
        self.read.side_effect = Failure('TRACKER_HOME_STATE_UNVERIFIED')
        self.assertNotIn('<form', self.fetch()[1])
        self.save.side_effect = Failure('TRACKER_HOME_ROLLBACK_UNCONFIRMED')
        status, page = self.submit(fields)
        self.assertEqual(status, 503)
        self.assertIn('could not be verified after the update failed', page)
        self.assertNotIn('<form', page)
        self.assertNotIn('Elevation saved', page)

    def test_only_direct_subnet_clients_can_open_the_listener(self):
        self.server.network = IPv4Network('172.16.0.0/12')
        self.assertTrue(self.server.verify_request(None, ('172.18.1.2', 50000)))
        self.assertFalse(self.server.verify_request(None, ('192.168.2.1', 50000)))
        self.assertFalse(self.server.verify_request(None, ('172.32.0.1', 50000)))

    def clock_challenge(self, **headers):
        status, body = self.fetch(path='/clock/challenge', **{'X-Tracker-Clock': '1', **headers})
        self.assertEqual(status, 200)
        return json.loads(body)['token']

    def clock_check(self, token, sample='1800000000123', **headers):
        return self.fetch('POST', '/clock/check', body=urlencode({'token': token, 'utc_ms': sample}),
                          **{'X-Tracker-Clock': '1', 'Content-Type': 'application/x-www-form-urlencoded', **headers})

    def test_clock_check_reads_on_open_and_accepts_one_fresh_sample(self):
        self.server.clock = Mock(return_value={'state': 'healthy', 'source': 'phone', 'reason': 'clocks_agree'})
        self.assertIn('id="clock-status"', self.fetch()[1])
        with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)) as conn:
            conn.request('GET', '/', headers={'Host': self.host})
            with conn.getresponse() as reply:
                self.assertIn("connect-src 'self'", reply.getheader('Content-Security-Policy'))
                reply.read()
        with patch('station_page.monotonic', return_value=24):
            token = self.clock_challenge()
        self.server.clock.assert_not_called()
        with patch('station_page.monotonic', return_value=25):
            status, body = self.clock_check(token)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['state'], 'healthy')
            self.assertIn('this device', json.loads(body)['message'])
            self.assertEqual(self.clock_check(token)[0], 403)
        self.server.clock.assert_called_once_with(1800000000123, 25)

    def test_time_tokens_expire_bind_to_client_and_host_and_allow_tabs(self):
        ip_host = f'127.0.0.1:{self.server.server_port}'
        self.server.clock = Mock(return_value={'state': 'repaired', 'source': 'receiver', 'reason': 'receiver_reference'})
        with patch('station_page.monotonic', return_value=50):
            old, current = self.clock_challenge(), self.clock_challenge()
            self.assertNotEqual(old, current)
            self.assertFalse(self.server.clock_token('127.0.0.2', self.host, submitted=current))
            self.assertEqual(self.clock_check(current, Host=ip_host)[0], 403)
            self.assertEqual(self.clock_check(current.replace('.', '.0', 1))[0], 403)
            self.assertEqual(self.clock_check(current, sample='1800000000')[0], 400)
            status, body = self.clock_check(current)
            self.assertEqual(status, 200)
            self.assertIn('retained receiver time', json.loads(body)['message'])
        with patch('station_page.monotonic', return_value=50 + CLOCK_WINDOW_SECONDS):
            self.assertEqual(self.clock_check(old)[0], 403)
        self.assertEqual(self.server.clock.call_count, 1)

    def test_clock_fetch_requires_own_origin_and_custom_header(self):
        self.server.clock = Mock()
        self.assertEqual(self.fetch(path='/clock/challenge')[0], 403)
        token = self.clock_challenge()
        for headers in ({'Origin': 'http://somewhere.invalid'}, {'Sec-Fetch-Site': 'cross-site'},
                        {'Sec-Fetch-Site': 'same-site'}, {'X-Tracker-Clock': 'x'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.fetch(path='/clock/challenge', **{'X-Tracker-Clock': '1', **headers})[0], 403)
                self.assertEqual(self.clock_check(token, **headers)[0], 403)
        self.server.clock.assert_not_called()

    def test_clock_failure_does_not_block_elevation(self):
        self.server.clock = Mock(side_effect=OSError())
        status, content = self.clock_check(self.clock_challenge(), Origin='null')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(content)['state'], 'unavailable')
        status, page = self.submit({**self.form(), 'home': '14'})
        self.assertEqual(status, 200)
        self.assertIn('verified in the running Tracker', page)
        self.server.clock.side_effect = None
        self.server.clock.return_value = {'state': 'uncertain', 'source': 'phone', 'reason': 'readback_unconfirmed'}
        status, content = self.clock_check(self.clock_challenge())
        self.assertIn('could not be verified', json.loads(content)['message'])

    @unittest.skipUnless(shutil.which('node'), 'JavaScript behavior test requires Node')
    def test_emitted_browser_script_checks_once_without_interfering_with_form(self):
        test = Path(__file__).with_name('station-clock-browser.cjs')
        subprocess.run(['node', str(test)], input=SCRIPT, text=True, check=True, timeout=5)

    def test_configuration_disallows_wildcard_or_other_interfaces(self):
        for address, interface in [('0.0.0.0', 'wlan0'), ('127.0.0.1', 'eth0'), ('224.0.0.251', 'wlan0')]:
            with self.subTest(address=address, interface=interface), self.assertRaises(ValueError):
                StationServer(address, 0, interface)
