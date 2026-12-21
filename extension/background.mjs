import { CollectorBridge } from './lib/bridge.mjs';

const bridge=new CollectorBridge(chrome);
const configureSidePanel=()=>chrome.sidePanel?.setPanelBehavior({openPanelOnActionClick:true});
function serialQueue() {
  let queue = Promise.resolve();
  return work => {
    const next = queue.then(work);
    queue = next.catch(() => {});
    return next;
  };
}
const browserWork = serialQueue();
const controls = serialQueue();
let queuedPoll;
const requestPoll = () => {
  queuedPoll ??= browserWork(() => {
    queuedPoll = undefined;
    return bridge.poll();
  });
  return queuedPoll;
};
const poll=()=>requestPoll().catch(()=>{});
const ensureAlarm=()=>chrome.alarms.create('iwork-collector-poll',{periodInMinutes:0.5});
chrome.runtime.onInstalled.addListener(()=>{ensureAlarm();poll();configureSidePanel();});
chrome.runtime.onStartup.addListener(()=>{ensureAlarm();poll();configureSidePanel();});
configureSidePanel();
chrome.alarms.onAlarm.addListener(alarm=>{if(alarm.name==='iwork-collector-poll')poll();});
chrome.downloads.onChanged.addListener(change=>{if(change.state)poll();});
chrome.runtime.onMessage.addListener((message,sender,respond)=>{
  // Only packaged extension pages can issue actions; never accept page messages.
  if(sender.id!==chrome.runtime.id || !sender.url?.startsWith(chrome.runtime.getURL(''))) return false;
  const allowed=new Set(['ping','capture','status','list_jobs','resume','cancel','open','job_detail',
    'operation_status','refresh_sources','archive_jobs','unarchive_jobs','delete_job']);
  if(message?.action==='state') {
    bridge.load().then(result=>respond({ok:true,result}),error=>respond({ok:false,error:{message:error.message}}));
  } else if(message?.action==='poll') {
    requestPoll().then(result=>respond({ok:true,result}),error=>respond({ok:false,error:{message:error.message}}));
  } else if(message?.action==='native' && allowed.has(message.method)) {
    const params = message.params || {};
    const preflight = message.method === 'capture' && params.retry_failed === true;
    const queue = preflight ? browserWork : controls;
    queue(() => bridge.request(message.method, params, {browserWork: preflight})).then(result => {
      respond({ok:true,result});
      if (['capture','resume','cancel','delete_job'].includes(message.method)) poll();
    },error=>respond({ok:false,error:{message:error.message,code:error.code}}));
  } else {respond({ok:false,error:{message:'不支持的操作'}});}
  return true;
});
