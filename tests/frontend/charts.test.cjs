const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

function render() {
  function element() {
    return {
      children: [], attrs: {}, addEventListener() {},
      append(child) { this.children.push(child); },
      setAttribute(key, value) { this.attrs[key] = value; },
    };
  }
  const document = { createElement: element, createElementNS: element,
    createTextNode: (text) => text, addEventListener() {} };
  const context = vm.createContext({ document, locale: () => 'ru', t: (key) => key });
  for (const file of ['charts.js', 'screens/stats.js']) {
    const js = fs.readFileSync(path.join(__dirname, '../../app/web/static/js', file), 'utf8');
    vm.runInContext(js.replace(/^import .*;\r?\n/gm, '').replace(/^export (?:default )?/gm, ''), context);
  }
  return context;
}

test('календарь и график учитывают смену нормы даже в день без записей', () => {
  const { kcalChart, kcalClass } = render();
  const days = [
    { kcal: 2000, target_kcal: 1500 }, { kcal: null, target_kcal: 2700 },
    { kcal: 2000, target_kcal: 2700 }, { kcal: 2700, target_kcal: 2700 },
  ];
  assert.deepEqual(days.map((d) => kcalClass(d, 2300)), ['over', 'none', 'low', 'ok']);
  const svg = kcalChart(days, 2300, () => 'день', false).children[0];
  const bars = svg.children.filter((el) => el.attrs.class?.startsWith('ch-bar'));
  assert.deepEqual(bars.map((el) => el.attrs.class), ['ch-bar ch-over', 'ch-bar ch-low', 'ch-bar ch-good']);
  const line = svg.children.find((el) => el.attrs.class === 'ch-target');
  assert.match(line.attrs.d, / H117 V/); // граница первой четверти области графика
});

test('постоянная цель остаётся горизонтальной, без цели линия отсутствует', () => {
  const { barChart } = render();
  const bars = [{ label: 'вт', v: 3000 }, { label: 'ср', v: 4500 }];
  const targetLine = (target) => barChart({ bars, target }).children[0].children
    .find((el) => el.attrs.class === 'ch-target');
  assert.doesNotMatch(targetLine(8000).attrs.d, /V/);
  assert.equal(targetLine(null), undefined);
});
