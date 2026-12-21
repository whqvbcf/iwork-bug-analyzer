import assert from 'node:assert/strict';
import test from 'node:test';
import { syncJobRows } from '../../extension/lib/rows.mjs';

// Minimal element stub: only the surface syncJobRows uses, with real move semantics.
// children is an HTMLCollection-like view (index + length, no array methods).
function childrenView(kids) {
  return new Proxy({}, {
    get(_, key) {
      if (key === 'length') return kids.length;
      if (typeof key === 'symbol') return undefined;
      const index = Number(key);
      return Number.isInteger(index) ? kids[index] : undefined;
    },
    ownKeys() {return [...kids.keys()].map(String).concat('length');},
    getOwnPropertyDescriptor() {return {enumerable: true, configurable: true};}
  });
}
function element(tag) {
  const kids = [];
  return {tagName: tag, kids, children: childrenView(kids), dataset: {}, style: {}, hidden: false, textContent: '', parent: null,
    attrs: {}, listeners: {},
    classList: {set: new Set(),
      add(...names) {names.forEach(name => this.set.add(name));},
      remove(...names) {names.forEach(name => this.set.delete(name));},
      toggle(name, force) {force ? this.set.add(name) : this.set.delete(name);},
      contains(name) {return this.set.has(name);}},
    setAttribute(key, value) {this.attrs[key] = String(value);},
    getAttribute(key) {return this.attrs[key];},
    addEventListener(type, fn) {(this.listeners[type] ??= []).push(fn);},
    click() {(this.listeners.click || []).forEach(fn => fn());},
    appendChild(child) {child.parent = this; kids.push(child); return child;},
    insertBefore(child, reference) {
      if (child.parent) child.parent.kids.splice(child.parent.kids.indexOf(child), 1);
      child.parent = this;
      const index = reference ? kids.indexOf(reference) : kids.length;
      kids.splice(index < 0 ? kids.length : index, 0, child);
      return child;
    },
    remove() {if (this.parent) {this.parent.kids.splice(this.parent.kids.indexOf(this), 1); this.parent = null;}}};
}
globalThis.document = {createElement: element};

const row = (id, extra = {}) => ({job_id: id, bug_id: id.replace('job_', ''), stage: '正在下载',
  active: true, terminal: false, completed: 1, total: 4, failed: 0, waiting: 0, percent: 25, ...extra});

test('more opens actions on its own job without changing selection and is unavailable offline', () => {
  const list = element('ul');
  const picked = [], actions = [];
  const rows = [row('job_a'), row('job_b', {title:'音频未恢复', timeLabel:'14:32', tone:'warning'})];
  const options = {online:true, onMore:id => actions.push(id)};
  syncJobRows(list, rows, 'job_a', id => picked.push(id), options);
  const entry = list.children[1];
  const button = entry.children[1];
  assert.equal(button.getAttribute('aria-label'), 'Bug b 更多操作');
  assert.equal(entry.children[0].children[5].textContent, '音频未恢复');
  assert.equal(entry.children[0].children[6].textContent, '14:32');
  assert.equal(entry.dataset.tone, 'warning');
  button.click();
  assert.deepEqual(actions, ['job_b']);
  assert.deepEqual(picked, []);
  syncJobRows(list, rows, 'job_a', () => {}, {...options, online:false});
  assert.equal(button.disabled, true);
  button.click();
  assert.deepEqual(actions, ['job_b']);
});

test('renders one focusable row per job with bug id, stage, material counts and a material-ratio bar', () => {
  const list = element('ul');
  syncJobRows(list, [row('job_a')], 'job_a', () => {});
  assert.equal(list.children.length, 1);
  const node = list.children[0].children[0];
  assert.equal(node.tagName, 'button');
  assert.equal(node.dataset.jobId, 'job_a');
  assert.equal(node.children[0].textContent, 'Bug a');
  assert.equal(node.children[1].textContent, '正在下载');
  assert.equal(node.children[2].textContent, '1 / 4');
  assert.equal(node.children[3].children[0].style.width, '25%');
});

test('unknown totals show activity instead of an invented percentage', () => {
  const list = element('ul');
  syncJobRows(list, [row('job_a', {total: 0, completed: 0, percent: null, stage: '正在检索'})], '', () => {});
  const node = list.children[0].children[0];
  assert.equal(node.children[2].textContent, '进行中');
  assert.equal(node.children[3].children[0].style.width, '');
  assert.ok(node.children[3].classList.contains('indeterminate'));
});

test('re-sync updates rows in place, keeping node identity for scroll and focus stability', () => {
  const list = element('ul');
  syncJobRows(list, [row('job_a'), row('job_b', {stage: '排队中', percent: 0, completed: 0})], 'job_a', () => {});
  const [first, second] = Array.from(list.children);
  syncJobRows(list, [row('job_a', {completed: 2, percent: 50}), row('job_b', {stage: '正在下载', percent: 25, completed: 1})], 'job_a', () => {});
  assert.equal(list.children[0], first);
  assert.equal(list.children[1], second);
  assert.equal(first.children[0].children[2].textContent, '2 / 4');
  assert.equal(first.children[0].children[3].children[0].style.width, '50%');
  assert.equal(second.children[0].children[1].textContent, '正在下载');
});

test('re-sync reorders, inserts and removes rows to match the model exactly', () => {
  const list = element('ul');
  syncJobRows(list, [row('job_a'), row('job_b'), row('job_c')], '', () => {});
  const [a, b, c] = Array.from(list.children);
  syncJobRows(list, [row('job_c'), row('job_d'), row('job_a')], '', () => {});
  assert.deepEqual(Array.from(list.children).map(node => node.dataset.jobId), ['job_c', 'job_d', 'job_a']);
  assert.equal(list.children[0], c);
  assert.equal(list.children[2], a);
  assert.equal(b.parent, null);
});

test('marks the selected row and only the selected row, and row clicks report the job id', () => {
  const list = element('ul');
  const picked = [];
  syncJobRows(list, [row('job_a'), row('job_b')], 'job_b', id => picked.push(id));
  const [first, second] = Array.from(list.children, entry => entry.children[0]);
  assert.equal(first.getAttribute('aria-current'), 'false');
  assert.equal(second.getAttribute('aria-current'), 'true');
  assert.ok(second.classList.contains('selected'));
  first.click();
  assert.deepEqual(picked, ['job_a']);
  syncJobRows(list, [row('job_a'), row('job_b')], 'job_a', id => picked.push(id));
  assert.equal(first.getAttribute('aria-current'), 'true');
  assert.equal(second.getAttribute('aria-current'), 'false');
  second.click();
  assert.deepEqual(picked, ['job_a', 'job_b']);
});

test('terminal rows keep failure and waiting counts visible', () => {
  const list = element('ul');
  syncJobRows(list, [row('job_a', {active: false, terminal: true, stage: '报告已生成 · 有缺口',
    failed: 2, waiting: 1, percent: 75, completed: 3})], '', () => {});
  const node = list.children[0].children[0];
  assert.equal(node.children[4].hidden, false);
  assert.equal(node.children[4].textContent, '2 项失败 · 1 项待浏览器');
  syncJobRows(list, [row('job_a', {active: false, terminal: true, stage: '采集完成', percent: 100, completed: 4})], '', () => {});
  assert.equal(list.children[0].children[0].children[4].hidden, true);
});
