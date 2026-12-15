"""Serve the ground station elevation setting on the MAX local management network."""
import argparse
import hashlib
import hmac
import json
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
import math
import os
from pathlib import Path
import signal
import socket
from threading import Lock, Thread
from time import monotonic
from urllib.parse import parse_qsl

from station_msl import Failure, read_station, save_station

CLOCK_WINDOW_SECONDS = 10
MAX_CLOCK_CHALLENGES = 128


# R2 Final's rig/wordmark.png and approved rig/rest.png, stored byte-for-byte.
ASSETS = {
    '/ascent-control-plus.png': 'ascent-control-plus.png',

}
ART_DIR = Path(__file__).with_name('station_assets')

STYLE = """
:root {color-scheme:dark;--canvas:#000;--surface:#121313;--ink:#e9e5dc;--soft:#b3afa6;
 --line:#3a3a37;--control:#77736c;--orange:#ff5a1f;--lime:#b7f000;
 --display:Bahnschrift,"Arial Narrow","Aptos Narrow","Segoe UI","Microsoft YaHei UI","Microsoft YaHei",sans-serif;
 --ui:"Segoe UI",Arial,"Microsoft YaHei UI","Microsoft YaHei",sans-serif;
 --mono:"Cascadia Mono","IBM Plex Mono","Roboto Mono",Consolas,"Microsoft YaHei Mono","Microsoft YaHei",monospace;
 font-size:100%}
*{box-sizing:border-box}
body{margin:0;background:var(--canvas);color:var(--ink);font:500 .9375rem/1.5 var(--mono)}
main{width:min(100%,37rem);margin:auto;padding:clamp(1rem,5vw,2rem)}
header{display:flex;align-items:center;flex-wrap:wrap;gap:.5rem 1rem;
 border-bottom:1px solid var(--control);padding:.35rem 0 1.15rem}
.wordmark{display:inline-grid;gap:.18rem;font:800 1.55rem/.95 var(--display);letter-spacing:.085em}
.wordmark span{color:var(--orange);font-size:.68em;letter-spacing:.105em}
.subtitle{padding-left:1rem;border-left:1px solid var(--control);color:var(--ink);
 font:700 .875rem/1.5 var(--mono);letter-spacing:.1em}
article{padding-top:clamp(1.25rem,4vw,1.75rem)}
h1{margin:0 0 1rem;font:700 clamp(1.45rem,5.4vw,1.9rem)/1.2 var(--mono)}
p{margin:.65rem 0;color:var(--soft)}
dl{margin:0 0 1.15rem}
dl div{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:baseline;gap:.15rem 1rem;
 padding:.55rem 0;border-bottom:1px solid var(--line)}
dt{color:var(--soft)}dd{margin:0;text-align:right;font:600 1rem/1.4 var(--mono);font-variant-numeric:tabular-nums}
label{display:block;font-weight:650;margin-bottom:.35rem}
input,button{font:inherit;min-height:2.85rem;width:100%;border:1px solid var(--control);
 border-radius:0;padding:.55rem .8rem}
input{background:var(--surface);color:var(--ink);font:600 1rem/1.5 var(--mono);font-variant-numeric:tabular-nums}
#hint,#clock-status{font-size:.875rem}button{margin-top:.35rem;background:var(--orange);color:#0a0a0a;
 font:700 1rem/1.4 var(--ui);border-color:transparent;cursor:pointer}
button:disabled{background:var(--control);cursor:wait}
:focus-visible{outline:3px solid var(--ink);outline-offset:3px}
#feedback:empty{display:none}#feedback:not(:empty){border-left:.2rem solid var(--control);
 margin:0 0 1rem;padding:.5rem .8rem;background:var(--surface);color:var(--ink)}
#feedback[data-tone=success]{border-color:var(--lime)}#feedback[data-tone=error]{border-color:var(--orange)}
a{color:var(--ink);text-underline-offset:.16em}

"""
SCRIPT = """
const form = document.querySelector('form');
if (form) {
  form.addEventListener('submit', () => {
    form.querySelector('button').disabled = true;
    const feedback = document.querySelector('#feedback');
    feedback.dataset.tone = 'pending';
    feedback.textContent = 'Saving elevation on the receiver…';
  });
}
const clockStatus = document.querySelector('#clock-status');
async function checkReceiverClock() {
  let timer;
  try {
    const controller = new AbortController();
    // Allow the bounded hardware operation and its independent readback to finish.
    timer = setTimeout(() => controller.abort(), 55000);
    const options = {
      headers: {'X-Tracker-Clock': '1'}, cache: 'no-store', mode: 'same-origin',
      credentials: 'same-origin', signal: controller.signal
    };
    clockStatus.textContent = 'Checking receiver clocks…';
    const challenge = await fetch('/clock/challenge', options);
    if (!challenge.ok) throw new Error();
    const {token} = await challenge.json();
    if (typeof token !== 'string' || !token) throw new Error();
    const result = await fetch('/clock/check', {
      ...options, method: 'POST', body: new URLSearchParams({token, utc_ms: String(Date.now())})
    });
    if (!result.ok) throw new Error();
    const {message} = await result.json();
    if (typeof message !== 'string' || !message) throw new Error();
    clockStatus.textContent = message;
  } catch {
    clockStatus.textContent = 'Receiver clock check unavailable. Reopen the page to check again.';
  } finally {
    clearTimeout(timer);
  }
}
if (clockStatus) checkReceiverClock();
if (form || clockStatus) {
  window.addEventListener('pageshow', event => {
    // A restored page can have an old settings revision or a completed POST.
    if (event.persisted) window.location.replace('/');
  });
}
"""

# These messages distinguish a rejected request from a write with uncertain side effects.
ERRORS = {
    'TRACKER_HOME_INVALID': (400, 'Enter a finite elevation between −100000 and 100000 metres.'),
    'TRACKER_HOME_CHANGED': (409, 'The receiver settings changed. Review the current values before saving again.'),
    'TRACKER_HOME_BUSY': (409, 'Another settings update is in progress. Refresh after it finishes.'),
    'TRACKER_HOME_PREVIOUS_RESTORED': (409, 'The update failed. The receiver restored its previous configuration.'),
    'TRACKER_HOME_ROLLBACK_UNCONFIRMED': (503, 'The previous configuration could not be verified after the update failed.'),
    'TRACKER_HOME_CONFIG_INVALID': (503, 'The receiver configuration could not be read.'),
    'TRACKER_HOME_GEOID_REQUIRED': (409, 'The receiver needs its geoid grid before setting elevation for the first time.'),
    'TRACKER_HOME_NOT_INSTALLED': (503, 'The Tracker receiver installation could not be verified.'),
}
UNAVAILABLE = (503, 'Tracker could not verify the receiver state. Refresh to read it again.')


def clock_message(result):
    state, reason, source = result['state'], result['reason'], result['source']
    if state == 'healthy':
        return ('Receiver clocks agree with this device’s time.' if source == 'phone'
                else 'Receiver clocks agree with retained receiver time.')
    if state == 'repaired':
        reference = 'this device’s time' if source == 'phone' else 'retained receiver time'
        return f'Receiver clocks updated and verified against {reference}.'
    return {
        'readback_unconfirmed': 'Receiver clock update could not be verified.',
        'clock_disagreement': 'Clock sources disagree. Receiver time is unconfirmed.',
        'reference_invalid': 'This device’s time could not be used to verify receiver time.',
        'reference_stale': 'The time sample expired. Reopen the page for a fresh check.',
        'busy': 'Another receiver clock check is in progress.',
        'not_commissioned': 'Clock recovery is unavailable on this receiver.',
    }.get(reason, 'Receiver clock state is unconfirmed.' if state == 'uncertain'
          else 'Receiver clock check unavailable.')


def elevation_text(value):
    # Preserve the stored precision when an operator reopens the editor.
    if value is None:
        return ''
    return str(int(value)) if value == int(value) else str(value)


LOCAL_NETWORKS = tuple(IPv4Network(net) for net in
                       ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16'))


class StationServer(ThreadingHTTPServer):
    # Close the listener promptly, then let an accepted save finish its readback or rollback.
    daemon_threads = False

    def __init__(self, address, port, interface='wlan0', *, read=read_station, save=save_station, clock=None):
        local = IPv4Interface(address)
        if interface == 'lo' and local.ip.is_loopback:
            pass
        elif (interface not in ('wlan0', 'eth0') or
              not any(local.network.subnet_of(network) for network in LOCAL_NETWORKS)):
            raise ValueError('Use the private IPv4 subnet assigned to the MAX Wi-Fi or Ethernet interface.')
        self.interface = interface
        self.network = local.network
        self.key = os.urandom(32)
        self.read, self.save = read, save
        self.clock = clock
        self.clock_lock = Lock()
        self.clock_challenges = {}
        super().__init__((str(local.ip), port), StationHandler)

    def server_bind(self):
        if self.interface != 'lo':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.interface.encode() + b'\0')
        super().server_bind()

    def verify_request(self, request, client_address):
        return IPv4Address(client_address[0]) in self.network

    def token(self, address, host, revision):
        message = '\0'.join((address, host, revision)).encode()
        return hmac.new(self.key, message, hashlib.sha256).hexdigest()

    def clock_token(self, address, host, *, submitted=None):
        """Issue or atomically consume one recent challenge from this interface."""
        now = monotonic()
        with self.clock_lock:
            self.clock_challenges = {n: end for n, end in self.clock_challenges.items() if end > now}
            if submitted is not None:
                nonce, sep, signature = submitted.partition('.')
                if len(nonce) != 32 or not sep or nonce not in self.clock_challenges:
                    return False
                expected = self.token(address, host, 'clock:' + nonce)
                if not signature.isascii() or not hmac.compare_digest(signature, expected):
                    return False
                del self.clock_challenges[nonce]
                return True
            if len(self.clock_challenges) >= MAX_CLOCK_CHALLENGES:
                return None
            nonce = os.urandom(16).hex()
            self.clock_challenges[nonce] = now + CLOCK_WINDOW_SECONDS
            return nonce + '.' + self.token(address, host, 'clock:' + nonce)



class StationHandler(BaseHTTPRequestHandler):
    timeout = 5
    server_version = 'Tracker'
    sys_version = ''

    def reply(self, code, content, kind='text/html'):
        text = isinstance(content, str)
        data = content.encode('utf-8') if text else content
        self.send_response(code)
        self.send_header('Content-Type', kind + ('; charset=utf-8' if text else ''))
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store' if text else 'private, max-age=3600')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self'; "
                         "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def authority(self):
        hosts = self.headers.get_all('Host', [])
        if len(hosts) == 1:
            host = hosts[0].lower()
            port = self.server.server_port
            names = ('tracker.local', 'tracker.local.', self.server.server_address[0])
            if any(host == f'{name}:{port}' or (port == 80 and host == name) for name in names):
                return host
        self.reply(403, 'Use the receiver’s local address or tracker.local.', 'text/plain')
        return None

    def page(self, host, code=200, message='', state=None):
        if state is None:
            try:
                state = self.server.read()
            except (Failure, OSError) as exc:
                if not message:
                    code, message = ERRORS.get(str(exc), UNAVAILABLE)
        settings = '<p><a href="/">Refresh receiver settings</a></p>'
        if state is not None:
            saved = elevation_text(state['home_msl_m'])
            active = elevation_text(state['active_home_msl_m'])
            running = state['running']
            applied = (active + ' m' if active else 'No elevation set') if running else 'Tracker stopped'
            revision = state['revision']
            token = self.server.token(self.client_address[0], host, revision)
            detail = ('Saving a changed elevation briefly restarts Tracker.' if running
                      else 'Tracker will use the saved elevation the next time it starts.')
            settings = f"""
<dl><div><dt>Saved on receiver</dt><dd>{saved + ' m' if saved else 'No elevation set'}</dd></div>
<div><dt>In use by Tracker</dt><dd>{applied}</dd></div></dl>
<form method="post" action="/" autocomplete="off">
<label for="home">Station elevation (m MSL)</label>
<input id="home" name="home" type="number" step="any" min="-100000" max="100000" required
 value="{saved}" aria-describedby="hint">
<p id="hint">Enter the ground antenna’s elevation in metres above mean sea level. {detail}</p>
<input type="hidden" name="revision" value="{escape(revision, quote=True)}">
<input type="hidden" name="token" value="{token}">
<button type="submit">Save on receiver</button></form>"""
        tone = 'error' if code >= 400 else 'success' if message else ''
        content = f'<p id="feedback" role="status" data-tone="{tone}">{escape(message)}</p>{settings}'
        content += '<p id="clock-status" role="status">Receiver clocks have not been checked on this visit.</p>'
        self.layout(code, 'Station elevation', content)

    def layout(self, code, heading, content):
        self.reply(code, f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{heading} · Tracker · ASCENT CONTROL+</title>
<link rel="stylesheet" href="/station.css"><script defer src="/station.js"></script></head>
<body><main><header><div class="wordmark" role="img" aria-label="ASCENT CONTROL+">ASCENT<span>CONTROL+</span></div>
<div class="subtitle">TRACKER</div></header>
<article><h1>{heading}</h1>{content}</article>
</main></body></html>""")

    def do_GET(self):
        host = self.authority()
        if not host:
            return
        if self.path == '/':
            self.page(host)
        elif self.path == '/clock/challenge':
            if not self.clock_request_allowed(host):
                self.reply(403, 'Open Tracker on the receiver’s local network.', 'text/plain')
                return
            token = self.server.clock_token(self.client_address[0], host)
            if token is None:
                self.reply(429, 'Clock check busy.', 'text/plain')
            else:
                self.reply(200, json.dumps({'token': token}), 'application/json')
        elif self.path == '/station.css':
            self.reply(200, STYLE, 'text/css')
        elif self.path == '/station.js':
            self.reply(200, SCRIPT, 'text/javascript')
        elif self.path in ASSETS:
            try:
                data = (ART_DIR / ASSETS[self.path]).read_bytes()
            except OSError:
                self.reply(404, 'Image unavailable.', 'text/plain')
            else:
                self.reply(200, data, 'image/png')
        else:
            self.reply(404, 'Page unavailable.', 'text/plain')

    def form_refused(self, message):
        content = f'<p>{escape(message)}</p><p><a href="/">Open the current form</a></p>'
        self.layout(403, 'Reopen station elevation', content)

    def origin_allowed(self, host):
        origins = self.headers.get_all('Origin', [])
        # Some phone browsers suppress the Origin. Signed, client-bound tokens
        # guard both mutations. Clock fetches additionally require a custom header.
        expected = {f'http://{host}'}
        if self.server.server_port == 80:
            expected.add('http://' + (host.removesuffix(':80') if host.endswith(':80') else host + ':80'))
        return (not origins or (len(origins) == 1 and origins[0] in expected | {'null'})) and (
            self.headers.get('Sec-Fetch-Site') != 'cross-site')

    def clock_request_allowed(self, host):
        sites = self.headers.get_all('Sec-Fetch-Site', [])
        return (self.origin_allowed(host) and (not sites or sites == ['same-origin'])
                and self.headers.get_all('X-Tracker-Clock', []) == ['1'])

    def do_POST(self):
        received = monotonic()
        host = self.authority()
        if not host:
            return
        clock_request = self.path == '/clock/check'
        if self.path != '/' and not clock_request:
            self.reply(404, 'Page unavailable.', 'text/plain')
            return
        if clock_request and not self.clock_request_allowed(host):
            self.reply(403, 'Open Tracker on the receiver’s local network.', 'text/plain')
            return
        if not self.origin_allowed(host):
            self.form_refused('The browser sent the form from a different site. Open it directly on the receiver.')
            return
        if self.headers.get_content_type() != 'application/x-www-form-urlencoded':
            self.reply(415, 'Use the station elevation form.', 'text/plain')
            return
        try:
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or self.headers.get('Transfer-Encoding'):
                raise ValueError
            length = int(lengths[0])
            if not 1 <= length <= 1024:
                raise ValueError
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            pairs = parse_qsl(body.decode('ascii'), strict_parsing=True, keep_blank_values=True, max_num_fields=3)
            fields = dict(pairs)
            required = {'token', 'utc_ms'} if clock_request else {'revision', 'token', 'home'}
            if len(pairs) != len(required) or set(fields) != required or not fields['token'].isascii():
                raise ValueError
        except (UnicodeError, ValueError, OSError):
            self.reply(400, 'Invalid form.', 'text/plain')
            return
        if clock_request:
            self.check_clock(host, fields, received)
            return
        revision = fields['revision']
        expected = self.server.token(self.client_address[0], host, revision)
        if not hmac.compare_digest(fields['token'], expected):
            self.form_refused('The form no longer matches this connection. Open it again before saving.')
            return
        try:
            value = float(fields['home'])
            if not math.isfinite(value) or abs(value) > 100000:
                raise ValueError
        except ValueError:
            self.page(host, *ERRORS['TRACKER_HOME_INVALID'])
            return
        try:
            state = self.server.save(value, revision)
        except (Failure, OSError) as exc:
            self.page(host, *ERRORS.get(str(exc), UNAVAILABLE))
            return
        if state['home_msl_m'] != value or (state['running'] and state['active_home_msl_m'] != value):
            self.page(host, *UNAVAILABLE, state=state)
            return
        message = ('Elevation saved on the receiver and verified in the running Tracker.'
                   if state['running'] else 'Elevation saved on the receiver. Tracker is stopped.')
        self.page(host, 200, message, state)

    def check_clock(self, host, fields, received):
        sample = fields['utc_ms']
        if len(sample) != 13 or not sample.isascii() or not sample.isdecimal():
            self.reply(400, 'Invalid time sample.', 'text/plain')
            return
        if not self.server.clock_token(self.client_address[0], host, submitted=fields['token']):
            self.reply(403, 'Clock challenge expired or already used.', 'text/plain')
            return
        try:
            if self.server.clock is None:
                # Optional clock support must not prevent the elevation editor from loading.
                from station_clock import sync_clock
                clock = sync_clock
            else:
                clock = self.server.clock
            result = clock(int(sample), received)
            message = clock_message(result)
        except (ImportError, OSError, RuntimeError, TypeError, KeyError, ValueError):
            result = {'state': 'unavailable'}
            message = 'Receiver clock check unavailable.'
        self.reply(200, json.dumps({'state': result['state'], 'message': message}), 'application/json')

    def log_message(self, _format, *_args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', required=True, help='Assigned MAX interface IPv4 address with prefix length')
    parser.add_argument('--interface', default='wlan0')
    parser.add_argument('--port', type=int, default=80)
    args = parser.parse_args()
    with StationServer(args.bind, args.port, args.interface) as server:
        def stop(_signum, _frame):
            Thread(target=server.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        server.serve_forever(poll_interval=.2)


if __name__ == '__main__':
    main()
