const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const script = fs.readFileSync('widget/tracker.js', 'utf8').split('// Embedded use is restricted by the host bootstrap CSP to its AC parent.')[1];
const handlers = {};
const elements = {};
for (const id of ['#home-apply', '#home-controls', '#home-elevation', '#home-unit', '#home-saved', '#home-result', '#home-refresh', '#station']) {
  elements[id] = {value: '', disabled: false, textContent: '', addEventListener: (type, fn) => { handlers[id + ':' + type] = fn; }};
}
elements['#home-unit'].value = 'm';
const outgoing = [];
let onMessage;
const parent = {postMessage: (data, origin) => outgoing.push({data, origin})};
const context = {refresh: () => {}, document: {documentElement: {dataset: {}}, querySelector: id => elements[id], referrer: 'http://127.0.0.1:1234/'},
  window: {parent, addEventListener: (type, fn) => { if (type === 'message') onMessage = fn; }},
  URL, crypto: {randomUUID: () => String(outgoing.length + 1)}, setTimeout, clearTimeout, Number, Map, Promise};
vm.runInNewContext(script, context);
const reply = (index, result, origin = 'http://127.0.0.1:1234', source = parent) => onMessage({origin, source,
  data: {type: 'ascent:tracker:home:result', requestId: outgoing[index].data.requestId, result}});
(async () => {
  assert.equal(outgoing[0].data.action, 'read');
  reply(0, {ok: true, home_msl_m: 10, geoid_mode: 'egm96', revision: 'r1'}, 'http://127.0.0.1:7777');
  assert.equal(elements['#home-saved'].textContent, '');
  reply(0, {ok: true, home_msl_m: 10, geoid_mode: 'egm96', revision: 'r1'});
  await new Promise(resolve => setImmediate(resolve));
  assert.match(elements['#home-saved'].textContent, /10.00 m MSL/);
  elements['#home-elevation'].value = '100';
  handlers['#home-elevation:input']();
  elements['#home-unit'].value = 'ft';
  handlers['#home-unit:change']();
  assert.equal(elements['#home-elevation'].value, '328.08');
  elements['#home-elevation'].value = '100';
  handlers['#home-elevation:input']();
  const apply = handlers['#home-apply:click']();
  assert.ok(Math.abs(outgoing[1].data.home_msl_m - 30.48) < 1e-9);
  assert.equal(outgoing[1].data.revision, 'r1');
  reply(1, {ok: true, home_msl_m: 30.48, geoid_mode: 'egm96', revision: 'r2', readback_verified: true});
  await apply;
  assert.match(elements['#home-result'].textContent, /verified/);
  const refresh = handlers['#home-refresh:click']();
  reply(2, {ok: true, home_msl_m: 10.1234567, geoid_mode: 'egm96', revision: 'r3'});
  await refresh;
  elements['#home-unit'].value = 'm';
  handlers['#home-unit:change']();
  assert.equal(elements['#home-elevation'].value, '10.12');
  const unchanged = handlers['#home-elevation:keydown']({key: 'Enter', preventDefault(){}});
  assert.equal(outgoing[3].data.home_msl_m, 10.1234567);
  reply(3, {ok: true, home_msl_m: 10.1234567, geoid_mode: 'egm96', revision: 'r4', readback_verified: true});
  await unchanged;
  console.log('Tracker home UI behavior passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
