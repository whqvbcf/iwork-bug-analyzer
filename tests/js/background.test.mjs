import test from 'node:test';
import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';

globalThis.crypto ??= webcrypto;
let listener;
const event={addListener(){}};
const actionEvent={addListener(value){this.listener=value;}};
const activatedEvent={addListener(value){this.listener=value;}};
const updatedEvent={addListener(value){this.listener=value;}};
const sidePanel={opened:[],closed:[],options:[],behaviors:[],tabState:{},open(options){this.opened.push(options);return Promise.resolve();},
  close(options){this.closed.push(options);return Promise.resolve();},
  setOptions(options){this.options.push(options);if(options.tabId!=null&&options.enabled!=null)this.tabState[options.tabId]=options.enabled;return Promise.resolve();},
  async getOptions({tabId}={}){return {enabled:this.tabState[tabId]??true,path:'popup.html'};},
  setPanelBehavior(options){this.behaviors.push(options);return Promise.resolve();}};
let releaseSessionWrite;
const session={value:{},setCalls:[],set(value){
  this.setCalls.push(value);
  return new Promise(resolve=>{releaseSessionWrite=()=>{Object.assign(this.value,structuredClone(value));resolve();};});
},async get(){return structuredClone(this.value);},async remove(key){delete this.value[key];}};
globalThis.chrome={
  runtime:{id:'test-extension',getURL:path=>'chrome-extension://test-extension/'+path,
    getManifest:()=>({side_panel:{default_path:'popup.html'}}),
    onInstalled:event,onStartup:event,onMessage:{addListener(value){listener=value;}},
    sendNativeMessage:async(host,request)=>({id:request.id,ok:true,result:{version:'1.0.0'}})},
  alarms:{onAlarm:event,create:async()=>{}},downloads:{onChanged:event},
  tabs:{onActivated:activatedEvent,onUpdated:updatedEvent,async get(tabId){return {id:tabId,windowId:2};}},
  action:{onClicked:actionEvent},sidePanel,storage:{session},
};
await import('../../extension/background.mjs');

test('opens the side panel for the clicked tab and records that tab for capture',async()=>{
  const opening=actionEvent.listener({id:9,windowId:2,url:'https://iwork.faw.cn/bug/1'});
  assert.deepEqual(chrome.sidePanel.opened.at(-1),{tabId:9});
  await new Promise(resolve=>setImmediate(resolve));
  releaseSessionWrite();
  await opening;
  assert.deepEqual(chrome.sidePanel.opened.at(-1),{tabId:9});
  assert.equal(chrome.storage.session.setCalls.length,1);
  assert.deepEqual(chrome.storage.session.value.activeTicketTab,{tabId:9,windowId:2,url:'https://iwork.faw.cn/bug/1'});
});

test('tab activation and URL navigation dismiss the side panel and clear its ticket binding',async()=>{
  chrome.storage.session.value.activeTicketTab={tabId:9,windowId:2,url:'https://iwork.faw.cn/bug/1'};
  activatedEvent.listener({tabId:10,windowId:2});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(chrome.storage.session.value.activeTicketTab,undefined);
  assert.deepEqual(chrome.sidePanel.options.at(-1),{tabId:9,enabled:false});
  assert.deepEqual(chrome.sidePanel.closed.at(-1),{tabId:9});
  chrome.storage.session.value.activeTicketTab={tabId:9,windowId:2,url:'https://iwork.faw.cn/bug/1'};
  updatedEvent.listener(9,{url:'https://iwork.faw.cn/bug/2'},{id:9,windowId:2});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(chrome.storage.session.value.activeTicketTab,undefined);
  assert.deepEqual(chrome.sidePanel.options.at(-1),{tabId:9,path:'popup.html',enabled:true});
  assert.deepEqual(chrome.sidePanel.closed.at(-1),{tabId:9});
});

test('returning to a dismissed ticket tab re-enables its panel with an explicit path',async()=>{
  const opening=actionEvent.listener({id:9,windowId:2,url:'https://iwork.faw.cn/bug/1'});
  await new Promise(resolve=>setImmediate(resolve));
  releaseSessionWrite();
  await opening;
  activatedEvent.listener({tabId:10,windowId:2});
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(chrome.sidePanel.options.at(-1),{tabId:9,enabled:false});
  activatedEvent.listener({tabId:9,windowId:2});
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(chrome.sidePanel.options.at(-1),{tabId:9,path:'popup.html',enabled:true});
  const count=chrome.sidePanel.options.length;
  activatedEvent.listener({tabId:11,windowId:2});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(chrome.sidePanel.options.length,count);
});

test('resets remembered automatic toolbar behavior so action clicks reach the tab-scoped opener',()=>{
  assert.deepEqual(chrome.sidePanel.behaviors.at(-1),{openPanelOnActionClick:false});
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
