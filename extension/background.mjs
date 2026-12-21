import { CollectorBridge } from './lib/bridge.mjs';

const bridge=new CollectorBridge(chrome);
const configureActionClick=()=>chrome.sidePanel?.setPanelBehavior({openPanelOnActionClick:false});
let panelQueue=Promise.resolve();
let panelActionRevision=0;
function queuePanel(work) {
  const result=panelQueue.then(work);
  panelQueue=result.catch(()=>{});
  return result;
}
function bindAndOpenTicket(tab) {
  if (!chrome.sidePanel || tab.id == null) return Promise.resolve();
  const revision=++panelActionRevision;
  let opened;
  try {
    // The manifest's default panel is already enabled. Invoke open directly
    // inside the toolbar gesture instead of racing tab-specific setOptions.
    opened=chrome.sidePanel.open({tabId:tab.id}).then(
      ()=>({ok:true}),error=>({ok:false,error}));
  } catch(error) {
    console.error('无法打开 iWork 侧边栏', error);
    return Promise.resolve();
  }
  return queuePanel(async()=>{
  if (revision!==panelActionRevision) return;
  try {
    const openResult=await opened;
    if (!openResult.ok) throw openResult.error;
    await chrome.storage.session.set({activeTicketTab:{tabId:tab.id,windowId:tab.windowId,url:tab.url || ''}});
  } catch(error) {
    console.error('无法打开 iWork 侧边栏', error);
  }
  });
}
chrome.action.onClicked.addListener(tab=>bindAndOpenTicket(tab));

async function ensurePanelEnabled(tabId) {
  if (!chrome.sidePanel?.getOptions) return;
  const options=await chrome.sidePanel.getOptions({tabId}).catch(()=>null);
  // Enabling must carry an explicit path; a pathless enable leaves the tab
  // with an unusable panel entry. Only touch tabs we actually disabled.
  if (options?.enabled === false) {
    await chrome.sidePanel.setOptions({tabId, path:chrome.runtime.getManifest().side_panel.default_path, enabled:true}).catch(()=>{});
  }
}
function dismissPanelForTab(tabId, navigation=false) {
  const revision=panelActionRevision;
  return queuePanel(async()=>{
  if (revision!==panelActionRevision) return;
  if (tabId == null || !chrome.sidePanel?.setOptions) return;
  let activeTicketTab;
  let sessionReadable=true;
  try {
    ({activeTicketTab} = await chrome.storage.session.get('activeTicketTab'));
  } catch {
    sessionReadable=false;
  }
  if (!navigation && sessionReadable && (!activeTicketTab || activeTicketTab.tabId === tabId)) {
    await ensurePanelEnabled(tabId);
    return;
  }
  const panelTabId = navigation ? tabId : (activeTicketTab?.tabId ?? tabId);
  if (navigation && sessionReadable && activeTicketTab?.tabId && activeTicketTab.tabId !== tabId) return;
  await chrome.storage.session.remove('activeTicketTab').catch(()=>{});
  // Per-tab disable also works on Chrome versions without sidePanel.close().
  await chrome.sidePanel.setOptions({tabId:panelTabId, enabled:false}).catch(()=>{});
  if (chrome.sidePanel.close) {
    await chrome.sidePanel.close({tabId:panelTabId}).catch(()=>{});
  }
  // Keep the active tab eligible for the next toolbar click. Enabling a panel
  // does not open it, so the next click remains the only open gesture.
  await ensurePanelEnabled(tabId);
  });
}
chrome.tabs.onActivated?.addListener(({tabId})=>dismissPanelForTab(tabId));
chrome.tabs.onUpdated?.addListener((tabId, changeInfo)=>{
  if (changeInfo.url) dismissPanelForTab(tabId,true);
});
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
chrome.runtime.onInstalled.addListener(()=>{ensureAlarm();poll();configureActionClick();});
chrome.runtime.onStartup.addListener(()=>{ensureAlarm();poll();configureActionClick();});
configureActionClick();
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
