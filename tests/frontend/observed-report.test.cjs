const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('empty and prototype-shaped channel IDs remain distinct from all channels', () => {
  const summary = n => ({metrics: Object.fromEntries([
    ['terminal_count', n], ['success_count', n], ['failed_count', 0],
    ['terminal_success_rate', '1'], ['attempt_amount', '1.00'], ['success_amount', '1.00']
  ].map(([id, value]) => ['consumption.' + id, {value}])), groups: {}});
  const model = {by_currency: {USD: summary(4)}, slices: {USD: JSON.parse(
    '{"":null,"__proto__":null,"all":null}'
  )}};
  model.slices.USD[''] = summary(1);
  model.slices.USD['__proto__'] = summary(2);
  model.slices.USD.all = summary(1);
  class Element {
    constructor() { this.children = []; this.value = ''; this.textContent = ''; this.events = {}; }
    replaceChildren() { this.children = []; this.value = ''; }
    append(child) { if (!this.children.length) this.value = child.value; this.children.push(child); }
    addEventListener(name, fn) { this.events[name] = fn; }
  }
  const elements = new Map();
  const element = id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
  element('observed-data').textContent = JSON.stringify(model);
  const windowEvents = {}, parent = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../src/cardbi/web/static/observed-report.js'), 'utf8'), {
    document: {getElementById: element, createElement: () => new Element()},
    window: {parent, addEventListener(name, fn) { windowEvents[name] = fn; }}, echarts: {init: () => ({setOption() {}, resize() {}})}
  });
  const channel = element('channel');
  assert.equal(element('terminal').textContent, '4');
  let scrolled = 0;
  element('chapter-3').scrollIntoView = () => { scrolled++; };
  windowEvents.message({source: {}, data: {type: 'cardbi-observed-navigate', chapter: 'chapter-3'}});
  windowEvents.message({source: parent, data: {type: 'cardbi-observed-navigate', chapter: 'other'}});
  assert.equal(scrolled, 0);
  windowEvents.message({source: parent, data: {type: 'cardbi-observed-navigate', chapter: 'chapter-3'}});
  assert.equal(scrolled, 1);
  channel.value = 'channel:';
  channel.events.change();
  assert.equal(element('terminal').textContent, '1');
  channel.value = 'channel:__proto__';
  channel.events.change();
  assert.equal(element('terminal').textContent, '2');
  channel.value = 'channel:all';
  channel.events.change();
  assert.equal(element('terminal').textContent, '1');
  channel.value = 'all';
  channel.events.change();
  assert.equal(element('terminal').textContent, '4');
});
