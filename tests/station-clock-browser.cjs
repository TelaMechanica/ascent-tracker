'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const script = require('node:fs').readFileSync(0, 'utf8');

async function visit(fail) {
  const fetches = [], events = {}, navigation = [], timers = [];
  const clock = {textContent: ''};
  const feedback = {textContent: '', dataset: {}};
  const button = {disabled: false};
  const form = {
    querySelector: () => button,
    addEventListener: (name, cb) => { events[name] = cb; }
  };
  let now = 0;
  vm.runInNewContext(script, {
    window: {
      location: {replace: path => navigation.push(path)},
      addEventListener: (name, cb) => { events[name] = cb; }
    },
    document: {
      querySelector: selector => ({'form': form, '#clock-status': clock, '#feedback': feedback}[selector])
    },
    AbortController, URLSearchParams,
    Date: {now: () => { assert.equal(fetches.length, 1); return ++now; }},
    setTimeout: (_cb, delay) => { timers.push(delay); return 1; },
    clearTimeout: () => {},
    fetch: async (path, options) => {
      fetches.push({path, options});
      if (fail) throw Error('offline');
      if (path === '/clock/challenge') return {ok: true, json: async () => ({token: 'test-token'})};
      assert.equal(path, '/clock/check');
      return {ok: true, json: async () => ({state: 'healthy', message: 'Verified test result'})};
    }
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(fetches[0].path, '/clock/challenge');
  for (const {options} of fetches) {
    assert.equal(options.mode, 'same-origin');
    assert.equal(options.cache, 'no-store');
    assert.equal(options.headers['X-Tracker-Clock'], '1');
  }
  assert.equal(timers.length, 1);
  if (fail) {
    assert.equal(fetches.length, 1);
    assert.match(clock.textContent, /unavailable/);
  } else {
    assert.equal(fetches.length, 2);
    assert.equal(fetches[1].options.method, 'POST');
    assert.equal(fetches[1].options.body.get('utc_ms'), '1');
    assert.equal(fetches[1].options.body.get('token'), 'test-token');
    assert.equal(clock.textContent, 'Verified test result');
  }
  const count = fetches.length;
  events.pageshow({persisted: false});
  assert.deepEqual(navigation, []);
  assert.equal(fetches.length, count);
  assert.equal(button.disabled, false);
  events.submit();
  assert.equal(button.disabled, true);
  assert.match(feedback.textContent, /Saving elevation/);
  events.pageshow({persisted: true});
  assert.deepEqual(navigation, ['/']);
  assert.equal(fetches.length, count);
}

(async () => {
  await visit(false);
  await visit(true);
})().catch(error => { console.error(error); process.exitCode = 1; });
