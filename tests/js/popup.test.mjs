import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';

test('opening the popup does not collect until the capture button is clicked', async () => {
  const elements = new Map();
  const zeroDelayCallbacks = [];
  const intervalCallbacks = [];
  const calls = [];
  const job = {job_id:'job_fixture', bug_id:'123456'};
  const workspaceId = 'workspace';
  let tabQueries = 0;
  let captured = false;
  const originalDocument = globalThis.document;
  const originalChrome = globalThis.chrome;
  const originalSetTimeout = globalThis.setTimeout;
  const originalSetInterval = globalThis.setInterval;

  class Element {
    constructor() {
      this.children = [];
      this.listeners = new Map();
    }

    addEventListener(name, callback) {
      this.listeners.set(name, callback);
    }

    setAttribute() {}

    showModal() {
      this.open = true;
      queueMicrotask(() => {
        this.open = false;
        this.returnValue = 'cancel';
        this.listeners.get('close')();
      });
    }
  }

  globalThis.document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
  };
  globalThis.setTimeout = (callback, delay, ...args) => delay === 0
    ? zeroDelayCallbacks.push(() => callback(...args)) : originalSetTimeout(callback, delay, ...args);
  globalThis.setInterval = callback => intervalCallbacks.push(callback);
  globalThis.chrome = {
    runtime: {
      async sendMessage(message) {
        calls.push(message);
        if (message.method === 'list_jobs') return {ok:true, result:{workspace_id:workspaceId, jobs:[]}};
        if (message.method !== 'capture') throw new Error(`Unexpected method: ${message.method}`);
        const result = captured ? {outcome:'existing_job', job, workspace_id:workspaceId} : job;
        captured = true;
        return {ok:true, result};
      },
      openOptionsPage() {},
    },
    tabs: {
      async query() {
        tabQueries += 1;
        return [{id:7, url:`https://iwork.example/bug/${job.bug_id}`}];
      },
    },
    storage: {local:{async get() {return {selectors:{}};}}},
    scripting: {
      async executeScript({func}) {
        if (func.name === 'collectTicket') {
          return [{result:{bug_id:job.bug_id, description:'Details', coverage:{gaps:[]}}}];
        }
        if (func.name === 'iworkPageAttachments') return [{result:{names:[]}}];
        return [{result:null}];
      },
    },
  };

  try {
    await import('../../extension/popup.mjs');
    for (const callback of zeroDelayCallbacks) callback();
    await setImmediate();
    assert.equal(tabQueries, 0);
    assert.deepEqual(calls.map(call => call.method), ['list_jobs']);
    for (const callback of intervalCallbacks) await callback();
    assert.deepEqual(calls.map(call => call.method), ['list_jobs', 'list_jobs']);
    assert.equal(tabQueries, 0);

    const click = elements.get('capture').listeners.get('click');
    await Promise.all([click(), click()]);
    assert.equal(tabQueries, 1);
    const captures = calls.filter(call => call.method === 'capture');
    assert.equal(captures.length, 1);
    const [capture] = captures;
    assert.equal(capture.params.snapshot.bug_id, job.bug_id);
    assert.equal(capture.params.workspace_id, workspaceId);
    assert.equal(capture.params.prompt_existing, true);
    assert.notEqual(capture.params.automatic, true);
    assert.equal(elements.has('existing-capture-title'), false);

    await click();
    assert.equal(elements.get('existing-capture-title').textContent, `Bug ${job.bug_id} 已有采集任务`);
  } finally {
    globalThis.document = originalDocument;
    globalThis.chrome = originalChrome;
    globalThis.setTimeout = originalSetTimeout;
    globalThis.setInterval = originalSetInterval;
  }
});
