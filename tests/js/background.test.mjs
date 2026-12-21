import test from 'node:test';
import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';

globalThis.crypto ??= webcrypto;
let listener;
const event={addListener(){}};
globalThis.chrome={
  runtime:{id:'test-extension',getURL:path=>'chrome-extension://test-extension/'+path,
    onInstalled:event,onStartup:event,onMessage:{addListener(value){listener=value;}},
    sendNativeMessage:async(host,request)=>({id:request.id,ok:true,result:{version:'1.0.0'}})},
  alarms:{onAlarm:event,create:async()=>{}},downloads:{onChanged:event},
  sidePanel:{calls:[],setPanelBehavior(options){this.calls.push(options);return Promise.resolve();}},
};
await import('../../extension/background.mjs');

test('opens the persistent side panel from the extension action',()=>{
  assert.deepEqual(chrome.sidePanel.calls.at(-1),{openPanelOnActionClick:true});
});

test('accepts packaged options pages even when Chromium identifies their tab',async()=>{
  let resolve;
  const response=new Promise(done=>{resolve=done;});
  const accepted=listener({action:'native',method:'ping',params:{}},
    {id:'test-extension',url:'chrome-extension://test-extension/options.html',tab:{id:9}},resolve);
  assert.equal(accepted,true);
  assert.equal((await response).ok,true);
});
test('rejects page/content-script messages despite matching extension ID',()=>{
  assert.equal(listener({action:'native',method:'ping'},
    {id:'test-extension',url:'https://iwork.example/bug/123',tab:{id:9}},()=>{}),false);
});

test('status and cancellation respond while an extension download is waiting', {timeout:1500}, async()=>{
  const stored={};
  chrome.storage={local:{get:async()=>structuredClone(stored),set:async values=>Object.assign(stored,structuredClone(values))}};
  let releaseDownload;
  let startDownload;
  const waiting=new Promise(resolve=>{startDownload=resolve;});
  const pending=new Promise(resolve=>{releaseDownload=resolve;});
  chrome.downloads.search=async()=>[];
  chrome.downloads.download=async()=>{startDownload();return pending;};
  const task={task_id:'t',job_id:'j',name:'file.txt',url:'https://example.com/file',relative_path:'iwork-collector/j/t/file.txt'};
  let polls=0;
  chrome.runtime.sendNativeMessage=async(host,request)=>({id:request.id,ok:true,result:request.method==='browser_poll'
    ? {tasks:polls++===0?[task]:[]}
    : {job_id:'j',status:request.method==='cancel'?'cancelled':'waiting_browser'}});
  const sender={id:chrome.runtime.id,url:chrome.runtime.getURL('popup.html')};
  const send=message=>new Promise(resolve=>listener(message,sender,resolve));
  const poll=send({action:'poll'});
  try {
    await waiting;
    const controls=Promise.all([
      send({action:'native',method:'status',params:{job_id:'j'}}),
      send({action:'native',method:'cancel',params:{job_id:'j'}}),
    ]);
    let timer;
    try {
      const [status,cancel]=await Promise.race([controls,new Promise((resolve,reject)=>{
        timer=setTimeout(()=>reject(new Error('control requests waited for the browser download')),250);
      })]);
      assert.equal(status.result.status,'waiting_browser');
      assert.equal(cancel.result.status,'cancelled');
    } finally {clearTimeout(timer);}
  } finally {
    releaseDownload(1);
    await poll;
  }
  assert.equal(stored.collectorSummaries.jobs.j.status,'cancelled');
});
