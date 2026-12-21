import assert from 'node:assert/strict';
import test from 'node:test';
import * as progress from '../../extension/lib/progress.mjs';
const { progressView } = progress;

test('shows the active file, stage and elapsed time without inventing file percentages',()=>{
  const view=progressView({status:'processing',progress:{phase:'downloading',name:'车辆日志.zip',
    started_at:'2026-11-13T10:00:00Z',completed:1,total:3,failed:0}},Date.parse('2026-11-13T10:01:30Z'));
  assert.equal(view.stage,'正在下载');
  assert.equal(view.name,'车辆日志.zip');
  assert.match(view.text,/1\s*\/\s*3/);
  assert.match(view.text,/1分30秒/);
  assert.ok(Math.abs(view.percent-100/3)<1e-9); // material count, never download percentage
  assert.equal(view.active,true);
});

test('shows expanded bytes and completed members and recognizes real ready state',()=>{
  const active=progressView({status:'processing',progress:{phase:'extracting',name:'日志.zip',
    expanded_bytes:10485760,files_done:7,total:1,completed:0}});
  assert.match(active.text,/10.0 MiB/);
  assert.match(active.text,/7 个文件/);
  const done=progressView({status:'ready',progress:{phase:'complete',total:1,completed:1}});
  assert.equal(done.stage,'采集完成');
  assert.equal(done.percent,100);
  assert.equal(done.active,false);
  const failed=progressView({status:'partial',progress:{phase:'partial',total:1,completed:0,failed:1}});
  assert.equal(failed.percent,0);
  assert.equal(failed.active,false);
});

const job=(id,status,updated,extra={})=>({job_id:id,bug_id:id.replace('job_',''),status,updated_at:updated,...extra});

test('jobRows lists running, queued and browser-waiting tasks before newer terminal tasks',()=>{
  const jobs=[
    job('job_done','partial','2026-11-27T16:09:00+08:00'),
    job('job_run','processing','2026-11-27T16:00:00+08:00'),
    job('job_queue','captured','2026-11-27T15:50:00+08:00'),
    job('job_browser','waiting_browser','2026-11-27T15:40:00+08:00'),
    job('job_old','ready','2026-11-26T10:00:00+08:00'),
  ];
  const {rows}=progress.jobRows(jobs,'');
  assert.deepEqual(rows.map(r=>r.job_id),['job_run','job_queue','job_browser','job_done','job_old']);
  assert.equal(rows[0].active,true);
  assert.equal(rows[3].terminal,true);
});

test('jobRows selects the first row when nothing valid is selected',()=>{
  const jobs=[job('job_a','partial','2026-11-27T10:00:00+08:00'),job('job_b','processing','2026-11-27T09:00:00+08:00')];
  assert.equal(progress.jobRows(jobs,'').selectedId,'job_b');
  assert.equal(progress.jobRows(jobs,'job_gone').selectedId,'job_b');
});

test('jobRows keeps a valid selection even when it is not the first row',()=>{
  const jobs=[job('job_a','partial','2026-11-27T10:00:00+08:00'),job('job_b','processing','2026-11-27T09:00:00+08:00')];
  assert.equal(progress.jobRows(jobs,'job_a').selectedId,'job_a');
});

test('jobRows returns empty rows and empty selection for an empty list',()=>{
  assert.deepEqual(progress.jobRows([], 'job_a'),{rows:[],selectedId:''});
});

test('jobRows sorts missing or invalid dates last within a group and keeps input order on ties',()=>{
  const jobs=[
    job('job_nodate','partial',undefined),
    job('job_tie1','partial','2026-11-27T10:00:00+08:00'),
    job('job_bad','partial','not-a-date'),
    job('job_tie2','partial','2026-11-27T10:00:00+08:00'),
    job('job_new','partial','2026-11-27T11:00:00+08:00'),
  ];
  const {rows}=progress.jobRows(jobs,'');
  assert.deepEqual(rows.map(r=>r.job_id),['job_new','job_tie1','job_tie2','job_nodate','job_bad']);
});

test('jobRows does not modify the input array or job objects',()=>{
  const jobs=Object.freeze([
    Object.freeze(job('job_b','processing','2026-11-27T09:00:00+08:00',Object.freeze({progress:Object.freeze({total:2,completed:1})}))),
    Object.freeze(job('job_a','partial','2026-11-27T10:00:00+08:00')),
  ]);
  const before=JSON.stringify(jobs);
  progress.jobRows(jobs,'job_a');
  assert.equal(JSON.stringify(jobs),before);
  assert.equal(jobs[0].job_id,'job_b');
});

test('jobRows row model carries material counts, stage and flags but no elapsed text',()=>{
  const jobs=[job('job_run','processing','2026-11-27T16:00:00+08:00',{
    progress:{phase:'downloading',started_at:'2026-11-27T15:00:00+08:00',total:4,completed:1,failed:1},
    waiting_count:2})];
  const {rows}=progress.jobRows(jobs,'');
  const row=rows[0];
  assert.equal(row.bug_id,'run');
  assert.equal(row.stage,'正在下载');
  assert.equal(row.completed,1);
  assert.equal(row.total,4);
  assert.equal(row.failed,1);
  assert.equal(row.waiting,2);
  assert.equal(row.percent,25);
  assert.equal(row.active,true);
  assert.equal(row.terminal,false);
  assert.equal(row.text,undefined);
  assert.ok(!JSON.stringify(row).includes('已用'));
});

test('jobRows marks unknown totals as activity without inventing a percentage',()=>{
  const jobs=[job('job_run','processing','2026-11-27T16:00:00+08:00',{progress:{phase:'searching'}})];
  const {rows}=progress.jobRows(jobs,'');
  assert.equal(rows[0].percent,null);
  assert.equal(rows[0].total,0);
  assert.equal(rows[0].active,true);
});

test('progressView labels interrupted, blocked and cancelling states',()=>{
  assert.equal(progressView({status:'interrupted',progress:{phase:'interrupted'}}).stage,'任务已中断');
  assert.equal(progressView({status:'blocked',progress:{phase:'blocked'}}).stage,'任务被阻塞');
  assert.equal(progressView({status:'cancelling',progress:{phase:'cancelling'}}).stage,'正在取消');
});

test('jobRows ranks interrupted and blocked tasks ahead of newer completed ones',()=>{
  const jobs=[job('job_done','ready','2026-11-27T16:00:00+08:00'),
    job('job_interrupt','interrupted','2026-11-20T10:00:00+08:00'),
    job('job_block','blocked','2026-11-19T10:00:00+08:00')];
  const {rows}=progress.jobRows(jobs,'');
  assert.deepEqual(rows.map(r=>r.job_id),['job_interrupt','job_block','job_done']);
  assert.equal(rows[0].active,true);
  assert.equal(rows[2].terminal,true);
});

test('connectionText shows the cached sync time only while offline',()=>{
  assert.equal(progress.connectionText(true,'2026-11-27T16:00:00+08:00'),'本地助手已连接');
  const offline=progress.connectionText(false,'2026-11-27T16:00:00+08:00');
  assert.match(offline,/本地助手未连接/);
  assert.match(offline,/缓存/);
  assert.ok(offline.includes('16:00')||offline.includes('2026'));
  assert.equal(progress.connectionText(false,undefined),'本地助手未连接');
  assert.equal(progress.connectionText(false,'not-a-date'),'本地助手未连接');
});


test('row and detail colours reflect status independently of completed material counts', () => {
  for (const [status, failed, expected] of [
    ['partial', 0, 'warning'], ['partial', 1, 'error'], ['ready', 0, 'success'],
    ['processing', 0, 'active'], ['blocked', 0, 'error'], ['cancelled', 0, 'muted'],
  ]) {
    const item = job('job_a', status, '2026-12-17T16:00:00Z',
      {title:'任务标题', progress:{total:1, completed:failed ? 0 : 1, failed}});
    const [row] = progress.jobRows([item]).rows;
    assert.equal(row.tone, expected);
    assert.equal(progressView(item).tone, expected);
    assert.equal(row.title, item.title);
    assert.ok(row.timeLabel);
    if (status === 'partial') assert.match(row.stage, /缺口/);
  }
});
