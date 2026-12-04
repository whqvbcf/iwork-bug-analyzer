import assert from 'node:assert/strict';
import test from 'node:test';
import { createTaskPanel } from '../../extension/lib/task-panel.mjs';

const job = (id, status, updated) => ({job_id: id, bug_id: id, status, updated_at: updated});
const deferred = () => {let resolve, reject; const promise = new Promise((res, rej) => {resolve = res; reject = rej;}); return {promise, resolve, reject};};
const twoJobs = () => [job('job_new', 'processing', '2026-11-27T16:00:00+08:00'),
  job('job_old', 'partial', '2026-11-27T15:00:00+08:00')];

test('refresh does not stack overlapping fetches and updates jobs when the fetch lands', async () => {
  const panel = createTaskPanel();
  const first = deferred(), second = deferred();
  let calls = 0;
  const fetch = () => {calls += 1; return calls === 1 ? first.promise : second.promise;};
  const running = panel.refresh(fetch);
  assert.equal(await panel.refresh(fetch), false);
  assert.equal(calls, 1);
  first.resolve(twoJobs());
  assert.equal(await running, true);
  assert.equal(panel.view().selectedId, 'job_new');
  const next = panel.refresh(fetch);
  second.resolve([job('job_later', 'captured', '2026-11-27T17:00:00+08:00')]);
  await next;
  assert.equal(panel.view().selectedId, 'job_later');
});

test('a failed fetch releases the refresh guard', async () => {
  const panel = createTaskPanel();
  await assert.rejects(panel.refresh(async () => {throw new Error('offline');}));
  assert.equal(await panel.refresh(async () => twoJobs()), true);
});

test('view keeps a valid selection and falls back to the first row when it disappears', () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  panel.select('job_old');
  assert.equal(panel.view().selectedId, 'job_old');
  panel.setJobs([job('job_new', 'processing', '2026-11-27T16:00:00+08:00')]);
  assert.equal(panel.view().selectedId, 'job_new');
  panel.setJobs([]);
  assert.equal(panel.view().selectedId, '');
});

test('an action pins the job id at start and does not steal selection back when the user switched', async () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  panel.select('job_old');
  const gate = deferred();
  const seen = [];
  const running = panel.runAction('resume', async jobId => {seen.push(jobId); await gate.promise; return {job_id: 'job_replacement'};});
  panel.select('job_new');
  gate.resolve();
  await running;
  assert.deepEqual(seen, ['job_old']);
  assert.equal(panel.view().selectedId, 'job_new');
});

test('an action follows a replacement job id when the user did not switch', async () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  panel.select('job_old');
  await panel.runAction('resume', async () => ({job_id: 'job_replacement'}));
  panel.setJobs([job('job_replacement', 'captured', '2026-11-27T16:30:00+08:00'), ...twoJobs()]);
  assert.equal(panel.view().selectedId, 'job_replacement');
});

test('a busy action blocks a second click on the same button and is released afterwards', async () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  const gate = deferred();
  let calls = 0;
  const running = panel.runAction('cancel', async () => {calls += 1; await gate.promise;});
  assert.equal(panel.isBusy('cancel'), true);
  assert.equal(await panel.runAction('cancel', async () => {calls += 1;}), undefined);
  assert.equal(calls, 1);
  gate.resolve();
  await running;
  assert.equal(panel.isBusy('cancel'), false);
  assert.equal(panel.isBusy('resume'), false);
});

test('a refresh landing mid-action does not release the busy button', async () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  const gate = deferred();
  const running = panel.runAction('cancel', async () => gate.promise);
  await panel.refresh(async () => twoJobs());
  assert.equal(panel.isBusy('cancel'), true);
  gate.resolve();
  await running;
});

test('an action failure releases the busy button and propagates the error', async () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  await assert.rejects(panel.runAction('resume', async () => {throw new Error('任务正在处理中');}), /任务正在处理中/);
  assert.equal(panel.isBusy('resume'), false);
});

test('explicit capture selects the new task unless the user switched while it ran', async () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  panel.select('job_old');
  const gate = deferred();
  const running = panel.capture(async () => {await gate.promise; return {job_id: 'job_captured'};});
  gate.resolve();
  await running;
  panel.setJobs([job('job_captured', 'captured', '2026-11-27T16:30:00+08:00'), ...twoJobs()]);
  assert.equal(panel.view().selectedId, 'job_captured');

  const switched = createTaskPanel();
  switched.setJobs(twoJobs());
  switched.select('job_old');
  const gate2 = deferred();
  const running2 = switched.capture(async () => {await gate2.promise; return {job_id: 'job_captured'};});
  switched.select('job_new');
  gate2.resolve();
  await running2;
  switched.setJobs([job('job_captured', 'captured', '2026-11-27T16:30:00+08:00'), ...twoJobs()]);
  assert.equal(switched.view().selectedId, 'job_new');
});

test('silent capture never steals a valid selection but becomes selected when nothing was selected', async () => {
  const panel = createTaskPanel();
  panel.setJobs(twoJobs());
  panel.select('job_old');
  await panel.capture(async () => ({job_id: 'job_captured'}), {silent: true});
  assert.equal(panel.view().selectedId, 'job_old');

  const empty = createTaskPanel();
  await empty.capture(async () => ({job_id: 'job_captured'}), {silent: true});
  empty.setJobs([job('job_captured', 'captured', '2026-11-27T16:00:00+08:00')]);
  assert.equal(empty.view().selectedId, 'job_captured');
});

test('a manual capture during a silent check for a deleted job is queued exactly once', async () => {
  const panel = createTaskPanel();
  const gate = deferred();
  const automatic = panel.capture(() => gate.promise, {silent: true});
  const replacement = job('job_replacement', 'captured', '2026-12-04T11:00:00+08:00');
  let calls = 0;
  const manual = () => panel.capture(async () => {
    calls += 1;
    panel.setJobs([replacement]);
    return replacement;
  });
  const first = manual();
  const second = manual();
  assert.equal(calls, 0);
  gate.resolve(null);
  await automatic;
  assert.equal(await first, replacement);
  assert.equal(await second, undefined);
  assert.equal(calls, 1);
  assert.equal(panel.view().selectedId, replacement.job_id);
});
