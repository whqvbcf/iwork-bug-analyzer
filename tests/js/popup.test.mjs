import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import test from 'node:test';

function makeElement() {
  const element = {
    children:[], listeners:new Map(), dataset:{}, style:{}, hidden:false, disabled:false,
    classList:{values:new Set(), add(value){this.values.add(value);}, toggle(value,on){on?this.values.add(value):this.values.delete(value);}},
    addEventListener(name, fn) {this.listeners.set(name, fn);},
    setAttribute(name, value) {this[name] = value;},
    appendChild(child) {child.parent = this; this.children.push(child); return child;},
    append(...children) {children.forEach(child => this.appendChild(typeof child === 'string' ? {textContent:child} : child));},
    replaceChildren(...children) {this.children.forEach(child => {child.parent = undefined;});this.children=[];this.append(...children);},
    insertBefore(child, reference) {
      if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child),1);
      child.parent=this;
      const at=reference?this.children.indexOf(reference):-1;
      this.children.splice(at<0?this.children.length:at,0,child);
    },
    remove() {if(this.parent){this.parent.children.splice(this.parent.children.indexOf(this),1);this.parent=undefined;}},
    querySelector(selector) {return this.subnodes?.[selector];},
    click() {return this.listeners.get('click')?.();},
    focus() {},
  };
  return element;
}
function makeJob(id, extra={}) {
  return {job_id:'job_'+id, bug_id:id, title:'工单 '+id, status:'partial',
    progress:{completed:1,total:2,failed:1}, gaps:['audio_log.zip 下载中断','录屏缺失'],
    available_actions:['resume','archive','cancel'], revision:1, ...extra};
}
function setup({jobs= [makeJob('123456'),makeJob('123457')], existingCapture=false, denyTicketAccess=false, tabResults, storedTab}={}) {
  const elements=new Map();
  const intervals=[];
  const calls=[];
  let listGate;
  const get=id=>{if(!elements.has(id))elements.set(id,makeElement());return elements.get(id);};
  for(const id of ['job','empty','jobs','pages','notice','action-panel','confirm-delete','existing-capture',
    'material-panel','gap-box','activity-name','blocking','progress-track','resume-all']) get(id).hidden=true;
  const materials=get('show-materials');
  materials.subnodes={'.muted':makeElement(),'.chevron':makeElement()};
  const original={document:globalThis.document,chrome:globalThis.chrome,crypto:globalThis.crypto,setInterval:globalThis.setInterval};
  globalThis.document={getElementById:get,createElement:makeElement,createTextNode:text=>({textContent:text}),scrollingElement:{scrollTop:0}};
  globalThis.chrome={
    runtime:{async sendMessage({action,method,params}) {
      calls.push({action,method,params});
      if(action==='state')return {ok:true,result:{workspace_id:'test',jobs:Object.fromEntries(jobs.map(job=>[job.job_id,job]))}};
      if(method==='list_jobs') {
        if (listGate) {
          const gate = listGate;
          listGate = undefined;
          gate.started();
          await gate.promise;
        }
        const visible=jobs.filter(job=>Boolean(job.archived_at)===(params.view==='archived'));
        return {ok:true,result:{workspace_id:'test',jobs:visible.slice(params.offset,params.offset+params.limit),total:visible.length,deleted_job_ids:[]}};
      }
      if(method==='status')return {ok:true,result:structuredClone(jobs.find(job=>job.job_id===params.job_id))};
      if(method==='job_detail')return {ok:true,result:{job:structuredClone(jobs.find(job=>job.job_id===params.job_id)),
        targets:[{target_id:'log',name:'audio_log.zip',status:'failed'},{target_id:'steps',name:'复现说明.txt',status:'done'}]}};
      if(method==='resume')return {ok:true,result:{outcome:'accepted',job:jobs.find(job=>job.job_id===params.job_id)}};
      if(method==='archive_jobs'||method==='unarchive_jobs') {
        const selected=jobs.find(job=>job.job_id===params.job_ids[0]);
        if(method==='archive_jobs') {selected.archived_at='now';selected.available_actions=['unarchive'];}
        else {delete selected.archived_at;selected.available_actions=['resume','archive','cancel'];}
        return {ok:true,result:{items:[{outcome:'completed'}]}};
      }
      if(method==='delete_job')return {ok:true,result:{outcome:'accepted',job:jobs.find(job=>job.job_id===params.job_id)}};
      if(method==='capture')return {ok:true,result:existingCapture
        ? {outcome:'existing_job',job:jobs[0],workspace_id:'test'} : {job:jobs[0]}};
      throw Error('Unexpected native method '+method);
    },openOptionsPage(){}},
    tabs:{async get(id){calls.push({type:'tab-get',id});return storedTab?.tabId===id
      ? {id,windowId:storedTab.windowId,url:'https://iwork.faw.cn/development/project/defect?entityId=123456'} : undefined;},
      async query(query) {
      calls.push({type:'tab-query',query});
      if(tabResults?.length)return tabResults.shift();
      return [{id:1,url:'https://iwork.faw.cn/development/project/defect?entityId=123456'}];
    }},
    storage:{local:{async get(){return {selectors:{}};}},session:{async get(){return {activeTicketTab:storedTab};}}},
    scripting:{async executeScript({func}) {
      calls.push({type:'execute-script',func:func.name});
      if(denyTicketAccess)throw Error('Cannot access contents of the page. Extension manifest must request permission');
      if(func.name==='collectTicket')return [{result:{bug_id:'123456',description:'Details',coverage:{gaps:[]}}}];
      if(func.name==='iworkPageAttachments')return [{result:{names:[]}}];
      return [{result:null}];
    }}
  };
  globalThis.crypto={randomUUID};
  globalThis.setInterval=fn=>intervals.push(fn);
  return {get,elements,intervals,calls,jobs,
    holdNextList() {
      let start;
      let release;
      const started = new Promise(resolve => {start=resolve;});
      const promise = new Promise(resolve => {release=resolve;});
      listGate = {started:start,promise};
      return {started,release};
    },
    restore(){Object.assign(globalThis,original);}};
}

test('side panel keeps the task list visible while selection, materials and retry update inline', async t=>{
  const h=setup();t.after(h.restore);
  await import('../../extension/popup.mjs?side-list');
  assert.equal(h.get('job').hidden,false);
  assert.equal(h.get('jobs').hidden,false);
  assert.equal(h.get('bug-id').textContent,'Bug 123456');
  h.get('jobs').children[1].children[0].click();
  assert.equal(h.get('job').hidden,false);
  assert.equal(h.get('jobs').hidden,false);
  assert.equal(h.get('bug-id').textContent,'Bug 123457');
  await h.get('show-materials').click();
  assert.equal(h.get('material-panel').hidden,false);
  assert.equal(h.get('materials').children.length,2);
  const checkbox=h.get('materials').children[0].children[0].children[0];
  checkbox.checked=true;checkbox.listeners.get('change')();
  await h.get('resume').click();
  const request=h.calls.find(call=>call.method==='resume');
  assert.equal(request.params.job_id,'job_123457');
  assert.deepEqual(request.params.target_ids,['log']);
  assert.equal(h.get('jobs').children.length,2);
});

test('delete confirmation stays inline and cancellation makes no native request', async t=>{
  const h=setup();t.after(h.restore);
  await import('../../extension/popup.mjs?inline-delete');
  const started=h.get('delete-task').click();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.get('confirm-delete').hidden,false);
  assert.match(h.get('delete-title').textContent,/123456/);
  h.get('cancel-delete').click();
  await started;
  assert.equal(h.calls.some(call=>call.method==='delete_job'),false);
  const deleting=h.get('delete-task').click();
  await new Promise(resolve=>setImmediate(resolve));
  h.get('accept-delete').click();
  await deleting;
  assert.equal(h.calls.filter(call=>call.method==='delete_job').length,1);
  assert.equal(h.get('jobs').hidden,false);
});

test('existing capture choice is shown inline without opening a dialog',async t=>{
  const h=setup({existingCapture:true});t.after(h.restore);
  await import('../../extension/popup.mjs?inline-existing');
  const started=h.get('capture').click();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.get('existing-capture').hidden,false);
  assert.equal(h.get('existing-capture-title').textContent,'Bug 123456 已有采集任务');
  h.get('cancel-existing').click();
  await started;
  assert.equal(h.calls.filter(call=>call.method==='capture').length,1);
});

test('ticket access denial explains how to grant activeTab on the current ticket',async t=>{
  const h=setup({denyTicketAccess:true});t.after(h.restore);
  await import('../../extension/popup.mjs?active-tab-denied');
  await h.get('capture').click();
  assert.match(h.get('notice').textContent,/当前工单标签页点击工具栏中的扩展图标/);
});

test('capture resolves the active browser tab when the side-panel context query is empty',async t=>{
  const h=setup({tabResults:[[]],storedTab:{tabId:9,windowId:1}});t.after(h.restore);
  await import('../../extension/popup.mjs?resolve-active-ticket');
  await h.get('capture').click();
  assert.equal(h.calls.filter(call=>call.method==='capture').length,1);
  assert.equal(h.calls.filter(call=>call.type==='tab-get').length,1);
  assert.equal(h.calls.filter(call=>call.type==='execute-script').length>=3,true);
  assert.equal(h.calls.find(call=>call.method==='capture').params.snapshot.bug_id,'123456');
  assert.equal(h.get('notice').textContent,'采集任务已登记。');
});

test('archive tab switches the in-panel task list and keeps the selected task inline', async t=>{
  const archived=makeJob('123458',{archived_at:'now',available_actions:['unarchive']});
  const h=setup({jobs:[makeJob('123456'),archived]});t.after(h.restore);
  await import('../../extension/popup.mjs?inline-archive');
  await h.get('toggle-archive').click();
  assert.equal(h.get('jobs').children.length,1);
  assert.equal(h.get('bug-id').textContent,'Bug 123458');
  assert.equal(h.get('job').hidden,false);
  await h.get('recent-tab').click();
  assert.equal(h.get('jobs').children.length,1);
  assert.equal(h.get('bug-id').textContent,'Bug 123456');
});

test('view switches requested during an in-flight refresh are applied after it settles',async t=>{
  const archived=makeJob('123458',{archived_at:'now',available_actions:['unarchive']});
  const h=setup({jobs:[makeJob('123456'),archived]});t.after(h.restore);
  await import('../../extension/popup.mjs?deferred-view-switch');
  const gate=h.holdNextList();
  const polling=h.intervals[0]();
  await gate.started;
  await h.get('toggle-archive').click();
  assert.equal(h.get('toggle-archive').getAttribute?.('aria-pressed') ?? h.get('toggle-archive')['aria-pressed'],'true');
  gate.release();
  await polling;
  assert.equal(h.calls.filter(call=>call.method==='list_jobs').at(-1).params.view,'archived');
  assert.equal(h.get('jobs').children.length,1);
  assert.equal(h.get('bug-id').textContent,'Bug 123458');
});

test('a stalled list request times out, unblocks the view, and shows cached tasks',async t=>{
  const archived=makeJob('123458',{archived_at:'now',available_actions:['unarchive']});
  const h=setup({jobs:[makeJob('123456'),archived]});t.after(h.restore);
  const realSetTimeout=globalThis.setTimeout;
  const realClearTimeout=globalThis.clearTimeout;
  t.after(()=>{globalThis.setTimeout=realSetTimeout;globalThis.clearTimeout=realClearTimeout;});
  await import('../../extension/popup.mjs?stalled-list-timeout');
  let timeout;
  globalThis.setTimeout=(callback,delay,...args)=>{
    if(delay===15000){timeout=()=>callback(...args);return 77;}
    return realSetTimeout(callback,delay,...args);
  };
  globalThis.clearTimeout=handle=>{if(handle!==77)realClearTimeout(handle);};
  const gate=h.holdNextList();
  const switching=h.get('toggle-archive').click();
  await gate.started;
  assert.equal(h.get('view-loading').hidden,false);
  timeout();
  await switching;
  assert.equal(h.get('view-loading').hidden,true);
  assert.equal(h.get('toggle-archive')['aria-pressed'],'true');
  assert.equal(h.get('jobs').children.length,1);
  assert.equal(h.get('bug-id').textContent,'Bug 123458');
  assert.match(h.get('notice').textContent,/超时，已显示本地缓存/);
});

test('archiving and unarchiving move inline detail to the first visible task',async t=>{
  const h=setup({jobs:[makeJob('123456'),makeJob('123457')]});t.after(h.restore);
  await import('../../extension/popup.mjs?archive-detail-selection');
  await h.get('manage').click();
  h.get('action-list').children.find(button=>button.dataset.action==='archive').click();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.get('jobs').children.length,1);
  assert.equal(h.get('bug-id').textContent,'Bug 123457');
  await h.get('toggle-archive').click();
  assert.equal(h.get('bug-id').textContent,'Bug 123456');
  await h.get('manage').click();
  h.get('action-list').children.find(button=>button.dataset.action==='unarchive').click();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.get('jobs').hidden,true);
  assert.equal(h.get('job').hidden,true);
});
