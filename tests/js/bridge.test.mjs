import test from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { CollectorBridge } from '../../extension/lib/bridge.mjs';

globalThis.crypto ??= webcrypto;

test('archiving overrides an older list response and remains isolated by workspace', async () => {
  const chrome = browser();
  const bridge = new CollectorBridge(chrome);
  let workspace = 'space-a';
  const previous = {job_id: 'j', revision: 1, archived_at: null};
  chrome.runtime.sendNativeMessage = async (host, request) => ({id: request.id, ok: true, result:
    request.method === 'archive_jobs' ? {items: [{job: {...previous, revision: 2, archived_at: 'now'}}]} :
      {workspace_id: workspace, jobs: [previous], view: 'default'}});
  await bridge.request('list_jobs');
  await bridge.request('archive_jobs', {workspace_id: workspace});
  assert.deepEqual((await bridge.request('list_jobs')).jobs, []);
  assert.equal((await bridge.load()).jobs.j.archived_at, 'now');
  workspace = 'space-b';
  await bridge.request('list_jobs');
  assert.equal((await bridge.load()).jobs.j.archived_at, null);
});

test('only confirms revoked downloads after checking Chromium has stopped them', async () => {
  const chrome = browser();
  const bridge = new CollectorBridge(chrome);
  const attempt = {task_id: 'old', attempt_id: 'first', workspace_id: 'space', relative_path: task.relative_path};
  chrome.files.push({id: 12, filename: '/Downloads/' + attempt.relative_path, state: 'in_progress'});
  const messages = [];
  chrome.runtime.sendNativeMessage = async (host, request) => {
    messages.push(request);
    return {id: request.id, ok: true, result: {tasks: [], revoked: [attempt]}};
  };
  await bridge.poll();
  assert.equal(chrome.files[0].state, 'interrupted');
  assert.equal(messages.find(message => message.params?.status === 'cancel_ack').params.attempt_id, 'first');
});

test('deletion purges a cached job and rejects later stale summaries', async () => {
  const chrome = browser();
  const bridge = new CollectorBridge(chrome);
  const job = {job_id: 'job_gone', revision: 2};
  chrome.runtime.sendNativeMessage = async (host, request) => ({id: request.id, ok: true, result:
    request.method === 'delete_job' ? {deleted_job_id: job.job_id, workspace_id: 'space'} :
      {jobs: [job], workspace_id: 'space', view: 'default'}});
  await bridge.request('list_jobs');
  await bridge.request('delete_job', {workspace_id: 'space'});
  assert.deepEqual((await bridge.request('list_jobs')).jobs, []);
  assert.deepEqual((await new CollectorBridge(chrome).load()).jobs, {});
});

test('a compact page preserves same-revision gaps in the offline cache', async () => {
  const chrome = browser();
  const bridge = new CollectorBridge(chrome);
  let row = {job_id:'j', revision:4, status:'partial'};
  chrome.runtime.sendNativeMessage = async (host, request) => ({id:request.id, ok:true, result:
    request.method === 'list_jobs' ? {jobs:[row], workspace_id:'space'} : {...row, gaps:['原件缺失']}});
  await bridge.request('status', {workspace_id:'space', job_id:'j'});
  assert.deepEqual((await bridge.request('list_jobs')).jobs, [row]);
  assert.deepEqual((await bridge.load()).jobs.j.gaps, ['原件缺失']);
  row = {...row, revision:5, status:'ready'};
  assert.deepEqual((await bridge.request('list_jobs')).jobs, [row]);
  assert.equal((await bridge.load()).jobs.j.gaps, undefined);
});

const task={task_id:'t',job_id:'j',name:'原始日志.zip',url:'https://iwork.example/a',relative_path:'iwork-collector/j/t/原始日志.zip'};

test('files started by the ticket button use the ordinary managed download receipt', async () => {
  const chrome = browser();
  const pageUrl = 'https://iwork.faw.cn/development/project/defect?businessId=1&entityId=2';
  const attachment = {...task, url:pageUrl, page_url:pageUrl, page_tab_id:7, page_click:true};
  let onFilename;
  chrome.downloads.onDeterminingFilename = {
    addListener: listener => { onFilename = listener; },
    removeListener: listener => { if (onFilename === listener) onFilename = undefined; },
  };
  chrome.downloads.download = () => assert.fail('button already starts the download');
  chrome.runtime.sendNativeMessage = async (host, request) => {
    chrome.messages.push(request);
    const result = request.method === 'browser_poll' ? {tasks:[attachment]} : {accepted:true};
    return {id:request.id, ok:true, result};
  };
  chrome.scripting = {executeScript:async injection => {
    assert.equal(injection.target.tabId, 7);
    if (injection.args[3]) return [{result:{ok:true}}];
    const suggest = options => {
      if (options) chrome.files.push({id:10, state:'complete', filename:'/Downloads/'+options.filename});
    };
    onFilename({id:9, filename:attachment.name, referrer:pageUrl.replace('entityId=2','entityId=3')}, suggest);
    assert.equal(chrome.files.length, 0);
    onFilename({id:10, filename:attachment.name, referrer:pageUrl}, suggest);
    return [{result:{ok:true}}];
  }};
  const bridge = new CollectorBridge(chrome);
  assert.equal(onFilename, undefined);
  await bridge.poll();
  assert.equal(onFilename, undefined);
  await bridge.poll();
  const receipts = chrome.messages.filter(message => message.method === 'browser_result').map(message => message.params);
  assert.deepEqual(receipts.map(receipt => [receipt.status, receipt.download_id]), [['started', 10], ['complete', 10]]);
  assert.equal(receipts[1].path, '/Downloads/'+attachment.relative_path);
});

test('reports a retryable timeout when the ticket button produces no download', async () => {
  const chrome = browser();
  const pageUrl = 'https://iwork.faw.cn/development/project/defect?businessId=1&entityId=2';
  const attachment = {...task, url:pageUrl, page_url:pageUrl, page_tab_id:7, page_click:true};
  chrome.downloads.onDeterminingFilename = {addListener() {}, removeListener() {}};
  let expire;
  chrome.scripting = {executeScript: async ({args}) => {
    if (!args[3]) expire();
    return [{result:{ok:true}}];
  }};
  const bridge = new CollectorBridge(chrome);
  const setTimeout = globalThis.setTimeout;
  globalThis.setTimeout = callback => { expire = callback; };
  try {
    await assert.rejects(bridge.clickPageAttachment(attachment), /等待浏览器启动附件下载超时/);
  } finally {
    globalThis.setTimeout = setTimeout;
  }
});

test('uses the selected row OBS URL to give a cross-origin video a managed download ID', async () => {
  const chrome = browser();
  const pageUrl = 'https://iwork.faw.cn/development/project/defect?businessId=1&entityId=2';
  const attachment = {...task, name:'车机视频.mp4', page_url:pageUrl, page_tab_id:7,
    relative_path:'iwork-collector/j/t/车机视频.mp4'};
  const url = new URL('https://devops-obs.faw.cn/test-object');
  url.searchParams.set('response-content-disposition', `attachment;filename*=UTF-8''${encodeURIComponent(attachment.name)}`);
  url.searchParams.set('Signature', 'synthetic');
  chrome.downloads.onDeterminingFilename = {addListener() {}, removeListener() {}};
  chrome.scripting = {executeScript:async injection => [{result:injection.args[3] ? {ok:true} :
    {ok:true, downloadUrl:url.href}}]};
  const bridge = new CollectorBridge(chrome);
  assert.equal(await bridge.clickPageAttachment(attachment), 1);
  assert.deepEqual(chrome.files[0].options, {url:url.href, filename:attachment.relative_path,
    saveAs:false, conflictAction:'overwrite'});
  url.hostname = 'other.example.test';
  await assert.rejects(bridge.clickPageAttachment(attachment), /附件下载地址不属于 iWork 存储/);
  assert.equal(chrome.files.length, 1);
});

function browser() {
  const data={}; const messages=[]; const files=[]; const writes=[]; let offline=false;
  return {
    data,messages,files,writes,setOffline:value=>offline=value,
    storage:{local:{
      get:async keys=>{const list=Array.isArray(keys)?keys:[keys];const out={};for(const key of list)out[key]=structuredClone(data[key]);return out;},
      set:async value=>{writes.push(Object.keys(value));Object.assign(data,structuredClone(value));},
      remove:async keys=>{for(const key of (Array.isArray(keys)?keys:[keys]))delete data[key];}}},
    runtime:{sendNativeMessage:async(host,request)=>{
      assert.equal(host,'com.iwork.collector');
      if(offline) throw new Error('offline');
      messages.push(request);
      const result=request.method==='browser_poll'?{tasks:[task]}:request.method==='capture'?{job_id:'j',bug_id:'123',status:'waiting_browser'}:{accepted:true};
      return {id:request.id,ok:true,result};
    }},
    downloads:{download:async options=>{files.push({id:1,state:'in_progress',filename:'/Downloads/'+options.filename,options});return 1;},
      search:async query=>files.filter(file=>query.id===undefined||query.id===file.id),cancel:async id=>{files.find(file=>file.id===id).state='interrupted';}},
  };
}
test('persists original-name download associations and reports browser completion',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  await bridge.poll();
  assert.equal(chrome.files[0].options.filename,task.relative_path);
  assert.equal(chrome.files[0].options.conflictAction,'overwrite');
  assert.equal(chrome.data.collectorReceipts.downloads.t.download_id,1);
  chrome.files[0].state='complete';
  await new CollectorBridge(chrome).poll();
  assert.equal(chrome.files.length,1);
  const complete=chrome.messages.find(message=>message.method==='browser_result'&&message.params.status==='complete');
  assert.equal(complete.params.path,'/Downloads/'+task.relative_path);
});
test('comment image downloads fetch inside the page before starting the browser download', async () => {
  const chrome = browser();
  const original = chrome.runtime.sendNativeMessage;
  chrome.runtime.sendNativeMessage = async (host, request) => request.method === 'browser_poll'
    ? {id: request.id, ok: true, result: {tasks: [{...task, page_fetch: true, page_tab_id: 17,
        page_url: 'https://iwork.faw.cn/development/project/defect?entityId=1'}]}}
    : original(host, request);
  const scripts = [];
  chrome.scripting = {executeScript: async script => {scripts.push(script); return [{result: {ok: true, url: 'blob:https://iwork.faw.cn/image'}}];}};
  const bridge = new CollectorBridge(chrome);
  await bridge.poll();
  assert.equal(scripts[0].world, 'MAIN');
  assert.equal(scripts[0].target.tabId, 17);
  assert.equal(chrome.files[0].options.url, 'blob:https://iwork.faw.cn/image');
  assert.ok(!JSON.stringify(chrome.data).includes('blob:'));
});
test('a third-party image blocked by CORS can still use the browser download session', async () => {
  const chrome = browser();
  const original = chrome.runtime.sendNativeMessage;
  chrome.runtime.sendNativeMessage = async (host, request) => request.method === 'browser_poll'
    ? {id: request.id, ok: true, result: {tasks: [{...task, page_fetch: true, page_tab_id: 17}]}}
    : original(host, request);
  chrome.scripting = {executeScript: async () => [{result: {ok: false, browser_fallback: true, error: 'Failed to fetch'}}]};
  await new CollectorBridge(chrome).poll();
  assert.equal(chrome.files[0]?.options.url, task.url);
});
test('queues failed native notifications and retries on reconnection without duplicate downloads',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  await bridge.poll();
  chrome.setOffline(true);chrome.files[0].state='complete';
  await assert.rejects(()=>bridge.poll(), /offline/);
  assert.ok(chrome.data.collectorReceipts.outbox.some(entry=>entry.status==='complete'));
  chrome.setOffline(false);await new CollectorBridge(chrome).poll();
  assert.equal(chrome.data.collectorReceipts.outbox.length,0);
  assert.equal(chrome.files.length,1);
});
test('capture remembers job summaries but never persists snapshots or signed URLs',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  await bridge.request('capture',{snapshot:{bug_id:'123',url:'https://example.com/?token=secret'}});
  assert.equal(chrome.data.collectorSummaries.jobs.j.bug_id,'123');
  assert.ok(!JSON.stringify(chrome.data).includes('secret'));
});
test('recovers a browser download created before the worker saved its ID',async()=>{
  const chrome=browser();
  chrome.data.collectorState={jobs:{},downloads:{t:{...task,url:undefined,status:'starting'}},outbox:[]};
  chrome.files.push({id:7,state:'complete',filename:'/Downloads/'+task.relative_path});
  await new CollectorBridge(chrome).poll();
  assert.equal(chrome.files.length,1);
  assert.equal(chrome.data.collectorReceipts.downloads.t.download_id,7);
});
test('resume clears failed mappings and stale failure receipts so the same task can retry',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  chrome.data.collectorState={jobs:{},downloads:{t:{...task,status:'failed',download_id:5}},outbox:[{task_id:'t',download_id:5,status:'failed'}]};
  await bridge.request('resume',{job_id:'j'});
  await bridge.poll();
  assert.equal(chrome.files.length,1);
  assert.equal(chrome.data.collectorReceipts.downloads.t.download_id,1);
  assert.ok(!chrome.messages.some(message=>message.method==='browser_result'&&message.params.status==='failed'));
});
test('resume of a retired job clears failed downloads for the returned replacement job',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  chrome.data.collectorState={jobs:{},downloads:{t:{...task,status:'failed',download_id:5}},outbox:[{task_id:'t',download_id:5,status:'failed'}]};
  const original=chrome.runtime.sendNativeMessage;
  chrome.runtime.sendNativeMessage=async(host,request)=>request.method==='resume'
    ? {id:request.id,ok:true,result:{job_id:'j',bug_id:'123',status:'captured'}}
    : original(host,request);
  const result=await bridge.request('resume',{job_id:'retired-job'});
  assert.equal(result.job_id,'j');
  await bridge.poll();
  assert.equal(chrome.files.length,1);
  assert.equal(chrome.data.collectorReceipts.downloads.t.download_id,1);
  assert.ok(!chrome.messages.some(message=>message.method==='browser_result'&&message.params.download_id===5));
});
test('explicit recapture clears failed browser tasks for the returned job while silent capture keeps them',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  chrome.data.collectorState={jobs:{},downloads:{t:{...task,status:'failed',download_id:5}},outbox:[{task_id:'t',status:'failed'}]};
  await bridge.request('capture',{snapshot:{bug_id:'123'}});
  assert.equal(chrome.data.collectorReceipts.downloads.t.status,'failed');
  await bridge.request('capture',{snapshot:{bug_id:'123'},retry_failed:true});
  const retried=chrome.messages.findLastIndex(message=>message.method==='capture');
  const failure=chrome.messages.findIndex(message=>message.method==='browser_result'&&message.params.status==='failed');
  assert.ok(failure>=0&&failure<retried,'deliver the interrupted download before asking the helper to retry');
  assert.equal(chrome.data.collectorReceipts.downloads.t,undefined);
  assert.equal(chrome.data.collectorReceipts.outbox.length,0);
  await bridge.poll();
  assert.equal(chrome.files.length,1);
});
test('explicit recapture preserves an undelivered failure when the helper is still offline',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  chrome.data.collectorState={jobs:{},downloads:{t:{...task,status:'started',download_id:5}},outbox:[]};
  chrome.files.push({id:5,state:'interrupted',filename:'/Downloads/'+task.relative_path,error:'NETWORK_FAILED'});
  chrome.setOffline(true);
  await assert.rejects(()=>bridge.request('capture',{snapshot:{bug_id:'123'},retry_failed:true}),/offline/);
  assert.equal(chrome.data.collectorReceipts.downloads.t.status,'failed');
  assert.equal(chrome.data.collectorReceipts.outbox[0].status,'failed');
  chrome.setOffline(false);
  await bridge.request('capture',{snapshot:{bug_id:'123'},retry_failed:true});
  assert.deepEqual(chrome.messages.map(message=>message.method),['browser_result','capture']);
});
test('does not persist credentials echoed by browser or native error text',async()=>{
  const chrome=browser();
  chrome.runtime.sendNativeMessage=async()=>{throw new Error('failed https://example.com/a?token=private-value&file=1');};
  await assert.rejects(()=>new CollectorBridge(chrome).poll());
  assert.ok(!JSON.stringify(chrome.data).includes('private-value'));
});
test('turns rejected completed handoffs into failed evidence and continues independent downloads',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  await bridge.poll();chrome.files[0].state='complete';
  const original=chrome.runtime.sendNativeMessage;
  chrome.runtime.sendNativeMessage=async(host,request)=>{
    if(request.method==='browser_result'&&request.params.status==='complete') return {id:request.id,ok:false,error:{code:'collector_error',message:'文件不属于本任务已登记的浏览器下载路径'}};
    if(request.method==='browser_poll') return {id:request.id,ok:true,result:{tasks:[{...task,task_id:'other',relative_path:'iwork-collector/j/other/'+task.name}]}};
    return original(host,request);
  };
  await bridge.poll();
  assert.equal(chrome.files.length,2);
  assert.equal(chrome.data.collectorReceipts.downloads.t.status,'failed');
  assert.ok(chrome.messages.some(message=>message.method==='browser_result'&&message.params.task_id==='t'&&message.params.status==='failed'));
});
test('migrates a legacy combined blob into separate summary and receipt stores',async()=>{
  const chrome=browser();
  chrome.data.collectorState={jobs:{j:{job_id:'j',bug_id:'123',status:'ready'}},
    downloads:{t:{...task,status:'started',download_id:5}},outbox:[{task_id:'t',status:'started'}],
    last_error:'',last_sync:'2026-01-01T00:00:00.000Z'};
  const bridge=new CollectorBridge(chrome);
  const state=await bridge.load();
  assert.equal(state.jobs.j.bug_id,'123');
  assert.equal(state.downloads.t.download_id,5);
  assert.equal(state.outbox[0].status,'started');
  assert.equal(chrome.data.collectorSummaries.jobs.j.bug_id,'123');
  assert.equal(chrome.data.collectorReceipts.downloads.t.download_id,5);
  assert.equal(chrome.data.collectorState,undefined);
});
test('isolates stale and foreign receipts and preserves scope on a failed handoff',async()=>{
  const chrome=browser();
  const scoped={task_id:'t',workspace_id:'local',attempt_id:'current',download_id:1};
  const foreign={...scoped,task_id:'foreign',workspace_id:'other',status:'complete'};
  chrome.data.collectorReceipts={downloads:{},outbox:[foreign,
    {...scoped,attempt_id:'previous',status:'started'},
    {...scoped,status:'complete',path:'/bad/file'},
    {...scoped,task_id:'independent',status:'started'}]};
  const sent=[];
  chrome.runtime.sendNativeMessage=async(host,request)=>{
    const receipt=request.params;
    sent.push(receipt);
    if(request.method==='browser_poll') return {id:request.id,ok:true,result:{tasks:[]}};
    if(receipt.workspace_id==='other') return {id:request.id,ok:true,result:{receipt:'workspace_mismatch'}};
    if(receipt.attempt_id==='previous') return {id:request.id,ok:true,result:{receipt:'stale_attempt'}};
    if(receipt.status==='complete') return {id:request.id,ok:false,error:{code:'handoff_rejected',message:'invalid path'}};
    return {id:request.id,ok:true,result:{}};
  };
  await new CollectorBridge(chrome).poll();
  const failure=sent.find(receipt=>receipt.status==='failed');
  assert.equal(failure.attempt_id,'current');
  assert.equal(failure.workspace_id,'local');
  assert.ok(sent.some(receipt=>receipt.task_id==='independent'));
  assert.deepEqual(chrome.data.collectorReceipts.outbox,[foreign]);
});

test('a new attempt replaces the cached mapping without reusing the old download ID',async()=>{
  const chrome=browser();
  const fresh={...task,workspace_id:'local',attempt_id:'fresh',relative_path:`iwork-collector/local/j/t/fresh/${task.name}`};
  chrome.data.collectorReceipts={downloads:{t:{...fresh,attempt_id:'old',status:'failed',download_id:5}},outbox:[]};
  const original=chrome.runtime.sendNativeMessage;
  chrome.runtime.sendNativeMessage=(host,request)=>request.method==='browser_poll'
    ? Promise.resolve({id:request.id,ok:true,result:{tasks:[fresh]}}) : original(host,request);
  await new CollectorBridge(chrome).poll();
  assert.equal(chrome.files.length,1);
  assert.equal(chrome.data.collectorReceipts.downloads.t.attempt_id,'fresh');
  assert.equal(chrome.data.collectorReceipts.downloads.t.download_id,1);
});
test('a summary-only refresh does not rewrite the receipt store',async()=>{
  const chrome=browser();const bridge=new CollectorBridge(chrome);
  await bridge.request('capture',{snapshot:{bug_id:'123'}});
  const original=chrome.runtime.sendNativeMessage;
  chrome.runtime.sendNativeMessage=async(host,request)=>request.method==='list_jobs'
    ? {id:request.id,ok:true,result:{jobs:[{job_id:'j',bug_id:'123',status:'ready'}]}}
    : original(host,request);
  chrome.writes.length=0;
  await bridge.request('list_jobs',{});
  assert.deepEqual(chrome.writes.at(-1),['collectorSummaries']);
  assert.equal(chrome.data.collectorSummaries.jobs.j.status,'ready');
});
