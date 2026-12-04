import { autoExpandTicket, collectTicket } from './lib/collector.mjs';
import { collectIworkApiContext, mergeIworkApiContext } from './lib/iwork-api.mjs';
import { iworkPageAttachments } from './lib/page-attachments.mjs';
import { progressView, connectionText } from './lib/progress.mjs';
import { syncJobRows } from './lib/rows.mjs';
import { createTaskPanel } from './lib/task-panel.mjs';

const $=id=>document.getElementById(id);
const panel=createTaskPanel();
let autoCaptureStarted=false;
let online=false;
let workspaceId;
let jobView = 'default';
let offset = 0;
let focusJobId;
let total = 0;
const pageSize = 25;
let details;
const selectedTargets = new Set();
const rowActions = new Set();
const pendingRemovals = new Map();
let pageJobs = [];
let materialKey;
const reasons = {
  active_work: '任务仍在运行或排队', archived: '任务已归档', retry_pending: '重试已登记',
  cancel_in_progress: '任务正在取消，取消完成后可恢复', browser_cleanup_pending: '等待确认并清理浏览器下载副本',
  handoff_pending: '等待文件交接', wrong_ticket: '请打开对应的 iWork 工单', job_not_found: '找不到该任务',
  recapture_required: '旧目录已退役，请打开对应工单重新采集', no_retryable_targets: '没有可重试的材料',
  snapshot_changed: '工单内容已变化', network_interrupted: '网络中断，可重试',
  page_unavailable: '请打开对应工单并刷新来源', authorization_expired: '请登录 iWork 后刷新来源',
  insufficient_disk: '请释放证据目录所在磁盘的空间', evidence_needs_review: '请核对本地文件',
  worker_interrupted: '工作进程退出，未完成的材料可重试',
  delete_pending: '任务正在删除', cleanup_failed: '任务清理失败，请查看任务详情后重试',
};
async function call(message) {
  const response=await chrome.runtime.sendMessage(message);
  if(!response?.ok)throw new Error(response?.error?.message || '连接失败');
  return response.result;
}
const native=(method,params={})=>call({action:'native',method,params});
function notice(message=''){$('notice').textContent=message;$('notice').hidden=!message;}
function outcomeText(result) {
  if (result?.reason_code) return reasons[result.reason_code] || result.reason_code;
  return result?.outcome === 'accepted' ? '操作已受理' : '操作已完成';
}
function clearDetails() {
  details = undefined;
  selectedTargets.clear();
}
function checkboxItem(text, checked, change, disabled=false) {
  const item = document.createElement('li');
  const label = document.createElement('label');
  const input = document.createElement('input');
  input.type = 'checkbox';
  input.checked = checked;
  input.disabled = disabled;
  input.addEventListener('change', () => change(input.checked));
  label.append(input, document.createTextNode(text));
  item.append(label);
  return item;
}
function render() {
  const {rows,selectedId,job}=panel.view();
  $('empty').hidden=Boolean(job);$('job').hidden=!job;$('jobs').hidden=!rows.length;
  syncJobRows($('jobs'), rows, selectedId, id => {clearDetails();panel.select(id);render();},
    {online, isBusy:id => rowActions.has(id), onAction:runRowAction});
  $('toggle-archive').setAttribute('aria-pressed', String(jobView === 'archived'));
  $('toggle-archive').textContent = jobView === 'archived' ? '返回任务列表' : '归档列表';
  $('job-heading').textContent = jobView === 'archived' ? '已归档任务' : '最近任务';
  $('empty').textContent = jobView === 'archived' ? '没有已归档任务。' : '打开问题详情页，然后点击「采集当前 Bug」。';
  $('pages').hidden = total <= pageSize;
  $('previous-page').disabled = offset === 0;
  $('next-page').disabled = offset + pageSize >= total;
  $('page-label').textContent = `第 ${Math.floor(offset / pageSize) + 1} 页 · 共 ${total} 条`;
  $('capture').disabled=panel.isBusy('capture')||!online;
  $('refresh').disabled=panel.isBusy('refresh');
  if(!job)return;
  const actions = new Set(job.available_actions || []);
  const materials = details?.job_id === job.job_id ? details.targets : [];
  const canRefresh = actions.has('resume') && materials.some(item => item.next_action === 'refresh_sources');
  const enabled = {'open-report': !job.workspace_deleted, 'open-folder': !job.workspace_deleted,
    'show-materials': true, resume: actions.has('resume') && selectedTargets.size > 0, cancel: actions.has('cancel'),
    'refresh-sources': canRefresh, recapture: actions.has('recapture') || actions.has('unarchive'),
    archive: actions.has('archive'), unarchive: actions.has('unarchive')};
  for (const [id, allowed] of Object.entries(enabled)) {
    $(id).hidden = !allowed;
    $(id).disabled = !online || panel.isBusy(id);
  }
  $('resume').textContent = `重试选中材料（${selectedTargets.size}）`;
  $('material-panel').hidden = details?.job_id !== job.job_id;
  const key = JSON.stringify([job.job_id, materials, online, actions.has('resume'), [...selectedTargets]]);
  if (key !== materialKey) {
    materialKey = key;
    $('materials').replaceChildren(...materials.map(item => checkboxItem(
      [item.name, item.status === 'done' ? '已完成' : (reasons[item.reason_code] || item.failure_stage), item.message]
        .filter(Boolean).join(' · '), selectedTargets.has(item.target_id), checked => {
          if (checked) selectedTargets.add(item.target_id);
          else selectedTargets.delete(item.target_id);
          $('resume').hidden = !selectedTargets.size;
          $('resume').textContent = `重试选中材料（${selectedTargets.size}）`;
        }, !online || !actions.has('resume') || item.status === 'done')));
  }
  $('bug-id').textContent=`Bug ${job.bug_id}`;$('job-title').textContent=job.folder || '报告将在本机问题目录生成';
  const view=progressView(job);
  $('stage').textContent=view.stage;
  $('activity-name').textContent=view.name;
  $('activity-name').hidden=!view.name;
  $('progress-fill').style.width=`${view.percent??0}%`;
  $('progress-track').classList.toggle('active',view.active);
  $('progress-text').textContent=view.text;
  const blocking=job.blocking_reason || (job.browser_cleanup_pending ? reasons.browser_cleanup_pending : '');
  $('blocking').textContent=blocking;$('blocking').hidden=!blocking;
  const gaps=Array.isArray(job.gaps)?job.gaps:[];
  $('gap-box').hidden=!gaps.length;
  const visible=gaps.slice(0,3);
  if(gaps.length>3)visible.push(`其余 ${gaps.length-3} 项见报告。`);
  $('gaps').replaceChildren(...visible.map(gap=>{const item=document.createElement('li');item.textContent=gap;return item;}));
}
async function refresh(quiet=false) {
  const requestedView = jobView;
  const requestedOffset = offset;
  const requestedFocus = focusJobId;
  const stillCurrent = () => requestedView === jobView && requestedOffset === offset && requestedFocus === focusJobId;
  let applied = false;
  const ran=await panel.refresh(async()=>{
    try {
      const result=await native('list_jobs',{view:requestedView,offset:requestedOffset,limit:pageSize,focus_job_id:requestedFocus});
      if (!stillCurrent()) return pageJobs;
      applied = true;
      const switched = workspaceId && workspaceId !== result.workspace_id;
      workspaceId = result.workspace_id;
      if (switched) {
        clearDetails();
        pendingRemovals.clear();
        panel.select('');
      }
      online=true;
      total = result.total ?? result.jobs?.length ?? 0;
      $('connection').textContent=connectionText(true);
      if(!quiet)notice();
      pageJobs = result.jobs || [];
      const deleted = new Set(result.deleted_job_ids || []);
      for (const [jobId, {bugId, replacing}] of pendingRemovals) {
        if (deleted.has(jobId)) {
          pendingRemovals.delete(jobId);
          if (details?.job_id === jobId) clearDetails();
          notice(`Bug ${bugId} · ${replacing ? '已重新建立采集任务' : '任务已删除'}`);
        } else if (pageJobs.some(job => job.job_id === jobId && !job.delete_pending &&
          job.blocking_reason?.startsWith('任务清理失败'))) {
          pendingRemovals.delete(jobId);
          notice(`Bug ${bugId} · ${reasons.cleanup_failed}`);
        }
      }
      if (requestedFocus) {
        focusJobId = undefined;
        offset = result.offset ?? offset;
        if (pageJobs.some(job => job.job_id === requestedFocus)) panel.select(requestedFocus);
      }
      return pageJobs;
    } catch(error) {
      const cached=await call({action:'state'}).catch(()=>({jobs:{}}));
      if (!stillCurrent()) return pageJobs;
      applied = true;
      online=false;
      $('connection').textContent=connectionText(false,cached.last_sync);
      if(!quiet)notice(`无法连接本地助手。请完成本机安装，再点击刷新。${error.message}`);
      const jobs = Object.values(cached.jobs || {}).filter(job => Boolean(job.archived_at) === (jobView === 'archived'));
      total = jobs.length;
      const focusedIndex = requestedFocus ? jobs.findIndex(job => job.job_id === requestedFocus) : -1;
      if (focusedIndex >= 0) {
        offset = Math.floor(focusedIndex / pageSize) * pageSize;
        panel.select(requestedFocus);
      }
      focusJobId = undefined;
      pageJobs = jobs.slice(offset, offset + pageSize);
      return pageJobs;
    }
  });
  if (ran && !applied) return refresh(quiet);
  if (ran && offset && offset >= total) {
    offset = Math.max(0, Math.floor((total - 1) / pageSize) * pageSize);
    return refresh(quiet);
  }
  if (ran) {
    const {job} = panel.view();
    if (online && job && details?.job_id === job.job_id && details.revision !== job.revision) {
      await loadMaterials(job.job_id).catch(() => {});
    }
    render();
  }
}
async function action(name,work) {
  const running=panel.runAction(name,work);
  render();
  try{await running;}catch(error){notice(error.message);}
  render();
}
$('capture').addEventListener('click',async()=>{
  const running=panel.capture(()=>captureCurrentTab());
  notice('正在准备采集当前 Bug…');
  render();
  try{await running;}catch(error){notice(error.message);}
  render();
});
$('refresh').addEventListener('click',()=>action('refresh',()=>{
  call({action:'poll'}).catch(()=>{});
  return refresh();
}));
$('settings').addEventListener('click',()=>chrome.runtime.openOptionsPage());
function operate(method, params, workspace=workspaceId) {
  return native(method, {...params, workspace_id:workspace, operation_id:crypto.randomUUID()});
}
function confirmDeletion(bugId) {
  const dialog = $('confirm-delete');
  if (dialog.open) return Promise.resolve(false);
  $('delete-title').textContent = `删除 Bug ${bugId} 的采集任务？`;
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue === 'delete'), {once:true}));
}
async function runRowAction(action, jobId) {
  const workspace = workspaceId;
  const job = pageJobs.find(item => item.job_id === jobId);
  if (!online || !job || rowActions.has(jobId)) return;
  if (action === 'delete' && (!await confirmDeletion(job.bug_id) || workspace !== workspaceId)) return;
  rowActions.add(jobId);
  render();
  try {
    const params = {job_id:jobId, workspace_id:workspace};
    const method = action === 'refresh' ? (details?.job_id === jobId ? 'job_detail' : 'status') :
      action === 'delete' ? 'delete_job' : 'resume';
    const result = action === 'refresh' ? await native(method, params) : await operate(method, params, workspace);
    if (workspace !== workspaceId) return;
    const summary = method === 'status' ? result : result.job;
    if (result.deleted_job_id) {
      if (details?.job_id === jobId) clearDetails();
      pageJobs = pageJobs.filter(item => item.job_id !== jobId);
      total = Math.max(0, total - 1);
    } else if (summary) {
      pageJobs = pageJobs.map(item => item.job_id === jobId && (summary.revision ?? 0) >= (item.revision ?? 0) ? summary : item);
      if (result.targets && details?.job_id === jobId) {
        details = {job_id:jobId, targets:result.targets, revision:summary.revision};
      }
    }
    panel.setJobs(pageJobs);
    const message = action === 'refresh' ? '状态已刷新' : result.deleted_job_id ?
      ['任务已删除', result.browser_cleanup_pending && reasons.browser_cleanup_pending].filter(Boolean).join(' · ') :
      action === 'delete' && result.outcome === 'accepted' ? '正在停止并删除任务' : outcomeText(result);
    if (action === 'delete' && result.outcome === 'accepted') pendingRemovals.set(jobId, {bugId:job.bug_id});
    notice(`Bug ${job.bug_id} · ${message}`);
    if (action !== 'refresh') await refresh(true);
  } catch (error) {
    if (workspace === workspaceId) notice(error.message);
  } finally {
    rowActions.delete(jobId);
    render();
  }
}
async function loadMaterials(jobId) {
  const workspace = workspaceId;
  const result = await native('job_detail', {job_id:jobId, workspace_id:workspace});
  if (workspace === workspaceId && panel.view().selectedId === jobId) {
    details = {job_id:jobId, targets:result.targets, revision:result.job.revision};
    for (const target of result.targets) if (target.status === 'done') selectedTargets.delete(target.target_id);
  }
}
async function changePage(view, newOffset, focus) {
  jobView = view;
  offset = newOffset;
  focusJobId = focus;
  clearDetails();
  await refresh(true);
}
$('toggle-archive').addEventListener('click',()=>changePage(jobView === 'archived' ? 'default' : 'archived', 0));
$('previous-page').addEventListener('click',()=>changePage(jobView, Math.max(0, offset - pageSize)));
$('next-page').addEventListener('click',()=>changePage(jobView, offset + pageSize));
$('show-materials').addEventListener('click',()=>action('show-materials', loadMaterials));

async function archiveTask(method, jobId) {
  const result = await operate(method, {job_ids:[jobId]});
  notice(outcomeText(result.items?.[0] || result));
  await refresh(true);
}
$('archive').addEventListener('click',()=>action('archive',jobId=>archiveTask('archive_jobs',jobId)));
$('unarchive').addEventListener('click',()=>action('unarchive',jobId=>archiveTask('unarchive_jobs',jobId)));

for(const [id,method,extra] of [['open-report','open',{kind:'report'}],['open-folder','open',{kind:'folder'}],['resume','resume',{}],['cancel','cancel',{}]]) {
  $(id).addEventListener('click',()=>action(id,async jobId=>{
    if(!jobId)return;
    if(id==='open-report')notice('正在整理本地材料并更新报告…');
    const params = {job_id:jobId,...extra};
    if (method === 'resume' && selectedTargets.size) params.target_ids = [...selectedTargets];
    const result = method === 'open' ? await native(method,params) : await operate(method,params);
    if (method !== 'open') {
      const blocked = (result.items || []).filter(item => item.outcome === 'blocked');
      notice([outcomeText(result), ...blocked.map(item => {
        const target = details?.targets.find(target => target.target_id === item.target_id);
        return `${target?.name || item.target_id} · ${outcomeText(item)}`;
      })].join('；'));
      if (method === 'resume' && details?.job_id === jobId) await loadMaterials(jobId);
    }
    await refresh(true);
    return result?.job;
  }));
}
await refresh();
// Opening the extension on an iWork ticket performs the one-time page action for the
// user: expand lazy sections, wait for their SPA content, capture, and start the local
// worker. The button remains available for retry when the page is still loading.
async function readCurrentSnapshot({silent=false}={}) {
  if(!silent)notice('正在自动展开详情并读取当前页面…');
  const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
  if(!tab?.id||!/^https?:/.test(tab.url || ''))throw new Error('请先打开 HTTP 或 HTTPS 的问题详情页');
  if(!/iwork|(?:bugs?|tickets?|issues?|defect)/iu.test(tab.url || '')) {
    if(silent)return null;
  }
  const {selectors={}}=await chrome.storage.local.get('selectors');
  await chrome.scripting.executeScript({target:{tabId:tab.id},func:autoExpandTicket,args:[{passes:8,waitMs:300}]});
  let capture;
  for(let attempt=0;attempt<5;attempt+=1) {
    const [inventory] = await chrome.scripting.executeScript({target:{tabId:tab.id},func:iworkPageAttachments,args:[tab.url]});
    [capture]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:collectTicket,args:[selectors, inventory?.result?.names || []]});
    const snapshot=capture?.result;
    const hasEvidence=Boolean(snapshot?.description || Object.keys(snapshot?.fields || {}).length || snapshot?.comments?.length || snapshot?.attachments?.length || snapshot?.groups?.length || snapshot?.file_mentions?.length);
    if(hasEvidence || attempt===4)break;
    await new Promise(resolve=>setTimeout(resolve,500));
  }
  if(!capture?.result)throw new Error('无法读取页面，请确认页面已加载');
  let snapshot=capture.result;
  try {
    const [apiCapture]=await chrome.scripting.executeScript({
      target:{tabId:tab.id}, world:'MAIN', func:collectIworkApiContext
    });
    if(apiCapture?.result) snapshot=mergeIworkApiContext(snapshot,apiCapture.result);
  } catch(error) {
    snapshot.coverage.gaps.push(`iWork 评论/时间线接口采集失败：${error.message}`);
  }
  snapshot.page_tab_id = tab.id;
  return snapshot;
}
async function captureCurrentTab({silent=false}={}) {
  const workspace = workspaceId;
  const snapshot = await readCurrentSnapshot({silent});
  if (!snapshot) return null;
  const result = await native('capture', {snapshot, automatic:silent, prompt_existing:true, workspace_id:workspace});
  if (!result) {
    if (silent && !panel.isBusy('capture')) notice(`Bug ${snapshot.bug_id} · 任务已删除。重测请点击「采集当前 Bug」。`);
    return null;
  }
  if (result.outcome === 'existing_job') {
    return silent ? null : handleExistingCapture(result.job, snapshot, result.workspace_id);
  }
  if (!silent) notice('采集任务已登记。');
  await refresh(true);
  return result;
}
async function handleExistingCapture(job, snapshot, workspace) {
  const dialog = $('existing-capture');
  if (dialog.open || workspace !== workspaceId) return null;
  $('existing-capture-title').textContent = `Bug ${job.bug_id} 已有采集任务`;
  $('replace-capture').disabled = job.delete_pending;
  dialog.returnValue = '';
  dialog.showModal();
  const choice = await new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue), {once:true}));
  if (workspace !== workspaceId) return null;
  if (choice === 'refresh') {
    const latest = await native('status', {job_id:job.job_id, workspace_id:workspace});
    await changePage(latest.archived_at ? 'archived' : 'default', 0, latest.job_id);
    notice(`Bug ${job.bug_id} · 状态已刷新`);
    return latest;
  }
  if (choice !== 'replace') return null;
  const result = await operate('capture', {replace_job_id:job.job_id, snapshot}, workspace);
  if (workspace !== workspaceId) return null;
  if (result.outcome === 'accepted') {
    pendingRemovals.set(job.job_id, {bugId:job.bug_id, replacing:true});
    notice(`Bug ${job.bug_id} · 正在停止旧任务，清理后自动重新采集`);
    await refresh(true);
  } else if (result.outcome === 'completed' && result.job) {
    await changePage('default', 0, result.job.job_id);
    notice(`Bug ${job.bug_id} · 已重新建立采集任务`);
    return result.job;
  } else {
    notice(outcomeText(result));
  }
  return null;
}
$('recapture').addEventListener('click',()=>action('recapture',async jobId=>{
  const workspace = workspaceId;
  const job = pageJobs.find(item => item.job_id === jobId);
  if (!job) return null;
  return handleExistingCapture(job, await readCurrentSnapshot(), workspace);
}));
$('refresh-sources').addEventListener('click',()=>action('refresh-sources',async jobId=>{
  const workspace = workspaceId;
  const snapshot = await readCurrentSnapshot();
  const result = await operate('refresh_sources',{job_id:jobId,snapshot},workspace);
  if (result.job && ['snapshot_changed','recapture_required'].includes(result.reason_code)) {
    notice(outcomeText(result));
    return handleExistingCapture(result.job, snapshot, workspace);
  }
  if (result.outcome === 'completed') {
    notice('来源已刷新，可以重试未完成的材料。');
    if (workspace === workspaceId) await loadMaterials(jobId);
  } else notice(outcomeText(result));
  return result.job;
}));
setTimeout(()=>{
  if(autoCaptureStarted)return;
  autoCaptureStarted=true;
  panel.capture(()=>captureCurrentTab({silent:true}),{silent:true}).catch(error=>{
    if(error?.message && !panel.isBusy('capture'))notice(error.message);
  });
},0);
setInterval(()=>refresh(true),2000);
setInterval(()=>{
  const {job}=panel.view();
  if(job)$('progress-text').textContent=progressView(job).text;
},1000);
