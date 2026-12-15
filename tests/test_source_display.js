const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = require('node:fs').readFileSync('widget/tracker.js', 'utf8');
const elements = {};
const get = id => elements[id] ??= {dataset: {}, querySelector: get, addEventListener(){},
  replaceChildren(...rows){this.rows = rows;}};
const context = {document: {querySelector: get, createElement: () => ({
  cells: [], insertCell(){const cell = {}; this.cells.push(cell); return cell;}
})}};
vm.runInNewContext(source.slice(0,source.indexOf('async function refresh')), context);
const display = context.render;
display({state:'observed',sources:[],pairing:'legacy',linked:null});
assert.equal(get('#count').textContent,'0');
assert.equal(get('#link').textContent,'Not reported');
display({state:'observed',sources:['cot','crsf','mav'].map(protocol=>({
  name:'<fixture>',protocol,last_seen_seconds:2})),pairing:'configured',linked:true});
assert.deepEqual(get('tbody').rows.map(r=>r.cells[1].textContent),['CoT','CRSF','MAVLink']);
assert.equal(get('#link').dataset.live,'true');
display({state:'stale',sources:[],pairing:'saved',linked:false});
assert.equal(get('#count').textContent,'—');
assert.equal(get('#link').dataset.live,'false');
assert.equal(get('tbody').rows.length,0);

const html = require('node:fs').readFileSync('widget/index.html', 'utf8');
assert.match(html,/Front panel → AAT ESP32-S3/);
assert.match(html,/Flash CrowPanel application/);
assert.doesNotMatch(html,/Flash AAT firmware/i);
