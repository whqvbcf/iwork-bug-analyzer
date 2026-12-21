import { autoExpandTicket, collectTicket } from './lib/collector.mjs';
import { collectIworkApiContext, mergeIworkApiContext } from './lib/iwork-api.mjs';
import { iworkPageAttachments } from './lib/page-attachments.mjs';
import { progressView, connectionText } from './lib/progress.mjs';
import { syncJobRows } from './lib/rows.mjs';
import { createTaskPanel, taskActions } from './lib/task-panel.mjs';

const $=id=>document.getElementById(id);
const panel=createTaskPanel();
const LIST_REQUEST_TIMEOUT_MS = 15000;
let online=false;
let workspaceId;
let jobView = 'default';
let offset = 0;
let focusJobId;
let changingPage = false;
let total = 0;
const viewTotals = {default:null, archived:null};
const pageSize = 25;
let details;
let detailJob;
let navigationRevision = 0;
let gapsExpanded = false;
let deletionResolver;
let existingResolver;
let materialRequest = 0;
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
  let response;
  if (message.action === 'native' && message.method === 'list_jobs') {
    let timer;
    try {
      response = await Promise.race([
        chrome.runtime.sendMessage(message),
        new Promise((_, reject) => {
          timer = setTimeout(() => {
            const error = new Error('任务列表读取超时');
            error.code = 'request_timeout';
            reject(error);
          }, LIST_REQUEST_TIMEOUT_MS);
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  } else {
    response=await chrome.runtime.sendMessage(message);
  }
  if (!response?.ok) {
    const error = new Error(response?.error?.message || '连接失败');
    error.code = response?.error?.code;
    throw error;
  }
  return response.result;
}
const native=(method,params={})=>call({action:'native',method,params});
function notice(message=''){$('notice').textContent=message;$('notice').hidden=!message;}
function outcomeText(result) {
  if (result?.reason_code) return reasons[result.reason_code] || result.reason_code;
  return result?.outcome === 'accepted' ? '操作已受理' : '操作已完成';
}
function clearDetails() {
  materialRequest++;
  materialKey = undefined;
  details = undefined;
  selectedTargets.clear();
}
function closeDetail() {
  detailJob = undefined;
  clearDetails();
}
function switchWorkspace(next) {
  if (workspaceId === next) return;
  workspaceId = next;
  navigationRevision++;
  closeDetail();
  $('action-panel').hidden = true;
  if (deletionResolver) {deletionResolver(false); deletionResolver = undefined;}
  if (existingResolver) {existingResolver('cancel'); existingResolver = undefined;}
  pendingRemovals.clear();
  panel.select('');
}
function findJob(id) {
  return detailJob?.job_id === id ? detailJob : pageJobs.find(job => job.job_id === id);
}
function updateDetailJob(job) {
  if (!detailJob || job?.job_id !== detailJob.job_id || (job.revision ?? 0) < (detailJob.revision ?? 0)) return false;
  detailJob = job;
  return true;
}
function hasCurrentMaterials(job) {
  return Boolean(job && details?.job_id === job.job_id && details.revision === job.revision);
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
function openDetail(id) {
  const job = findJob(id);
  if (!job || changingPage) return;
  navigationRevision++;
  if (deletionResolver) finishDeletion(false);
  if (existingResolver) finishExistingCapture('cancel');
  detailJob = job;
  panel.select(id);
  clearDetails();
  gapsExpanded = false;
  $('action-panel').hidden = true;
  notice();
  render();
}

function closeActionPanel() {
  $('action-panel').hidden = true;
}

function renderActions() {
  const job = detailJob;
  const target = $('action-list');
  target.replaceChildren();
  if (!online || !job) return;
  const actions = taskActions(job);
  target.replaceChildren(...actions.map(([id, label]) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.dataset.action = id;
    if (id === 'delete' || id === 'cancel') button.classList.add('danger');
    button.addEventListener('click', () => {
      closeActionPanel();
      runRowAction(id, job.job_id);
    });
    return button;
  }));
}

function showActions() {
  $('action-panel').hidden = !$('action-panel').hidden;
  if (!$('action-panel').hidden) renderActions();
}

function render() {
  const {rows,selectedId}=panel.view();
  if (!changingPage && !detailJob && selectedId) detailJob = pageJobs.find(job => job.job_id === selectedId);
  const job = detailJob;
  $('job').hidden = !job;
  $('empty').hidden = Boolean(rows.length);
  $('jobs').hidden = !rows.length;
  syncJobRows($('jobs'), rows, selectedId, openDetail,
    {online, loading:changingPage, isBusy:id => rowActions.has(id)});
  $('toggle-archive').setAttribute('aria-pressed', String(jobView === 'archived'));
  $('toggle-archive').classList.toggle('active', jobView === 'archived');
  $('recent-tab').classList.toggle('active', jobView !== 'archived');
  $('recent-tab').setAttribute('aria-pressed', String(jobView !== 'archived'));
  $('recent-total').textContent = viewTotals.default ?? '';
  $('archive-total').textContent = viewTotals.archived ?? '';
  $('view-loading').hidden = !changingPage;
  $('jobs').setAttribute('aria-busy', String(changingPage));
  $('empty').textContent = jobView === 'archived' ? '没有已归档任务。' : '打开 iWork 工单后，点击上方「采集当前工单」。';
  $('pages').hidden = total <= pageSize;
  $('previous-page').disabled = offset === 0;
  $('next-page').disabled = offset + pageSize >= total;
  $('page-label').textContent = `第 ${Math.floor(offset / pageSize) + 1} 页 · 共 ${total} 条`;
  $('capture').disabled=panel.isBusy('capture')||!online;
  $('refresh').disabled=panel.isBusy('refresh');
  $('connection').setAttribute('data-online', String(online));
  if (!job) return;

  const actions = new Set(job.available_actions || []);
  const expanded = details?.job_id === job.job_id;
  const currentMaterials = hasCurrentMaterials(job);
  const materials = expanded ? details.targets : [];
  const canRefresh = actions.has('resume') && materials.some(item => item.next_action === 'refresh_sources');
  const enabled = {'open-report': !job.workspace_deleted, 'open-folder': !job.workspace_deleted,
    'show-materials': true, resume: actions.has('resume') && selectedTargets.size > 0,
    'refresh-sources': canRefresh, manage:true, 'detail-refresh':true, 'delete-task':online};
  $('resume-all').hidden = !actions.has('resume');
  $('resume-all').disabled = !online || rowActions.has(job.job_id);
  $('delete-task').disabled = !online || rowActions.has(job.job_id);
  for (const [id, allowed] of Object.entries(enabled)) {
    $(id).hidden = !allowed;
    const needsMaterials = id === 'resume' || id === 'refresh-sources';
    $(id).disabled = !online || panel.isBusy(id) || rowActions.has(job.job_id) || (needsMaterials && !currentMaterials);
  }
  $('material-heading').textContent = `采集材料 · ${job.progress?.total ?? materials.length}`;
  $('show-materials').querySelector('.muted').textContent = expanded ? ' · 收起材料' : ' · 点击查看';
  $('show-materials').querySelector('.chevron').textContent = expanded ? '⌃' : '⌄';
  $('show-materials').setAttribute('aria-expanded', String(expanded));
  $('resume').textContent = `重试选中材料（${selectedTargets.size}）`;
  $('material-panel').hidden = !expanded;
  const canSelect = online && currentMaterials && actions.has('resume');
  const key = JSON.stringify([job.job_id, materials, canSelect, expanded]);
  if (key !== materialKey) {
    materialKey = key;
    $('materials').replaceChildren(...materials.map(item => checkboxItem(
      [item.name, item.status === 'done' ? '已完成' : (reasons[item.reason_code] || item.failure_stage), item.message]
        .filter(Boolean).join(' · '), selectedTargets.has(item.target_id), checked => {
          if (checked) selectedTargets.add(item.target_id);
          else selectedTargets.delete(item.target_id);
          $('resume').hidden = !selectedTargets.size;
          $('resume').textContent = `重试选中材料（${selectedTargets.size}）`;
        }, !canSelect || item.status === 'done')));
  }
  $('bug-id').textContent = `Bug ${job.bug_id}`;
  $('job-title').textContent = job.title || '工单证据';
  $('folder').textContent = job.folder || '报告将在本机问题目录生成';
  const view=progressView(job);
  $('job').dataset.tone = view.tone;
  $('stage').textContent=view.stage;
  $('activity-name').textContent=view.name;
  $('activity-name').hidden=!view.name;
  $('progress-fill').style.width=`${view.percent??0}%`;
  $('progress-track').classList.toggle('active',view.active);
  $('progress-track').hidden = !view.active && view.percent === null;
  $('progress-text').textContent=view.text;
  const blocking=job.blocking_reason || (job.browser_cleanup_pending ? reasons.browser_cleanup_pending : '');
  $('blocking').textContent=blocking;$('blocking').hidden=!blocking;
  const gaps=Array.isArray(job.gaps)?job.gaps:[];
  $('gap-box').hidden=!gaps.length;
  $('gap-heading').textContent = `仍需补充 · ${gaps.length}`;
  $('toggle-gaps').hidden = gaps.length <= 1;
  $('toggle-gaps').textContent = gapsExpanded ? '收起' : '查看全部';
  $('toggle-gaps').setAttribute('aria-expanded', String(gapsExpanded));
  const visible = gapsExpanded ? gaps : gaps.slice(0, 1);
  $('gaps').replaceChildren(...visible.map(gap=>{const item=document.createElement('li');item.textContent=gap;return item;}));
}
async function refreshDetailStatus(quiet) {
  const job = detailJob;
  if (!online || !job || pageJobs.some(row => row.job_id === job.job_id && Array.isArray(row.gaps))) return;
  const navigation = navigationRevision;
  const workspace = workspaceId;
  const stillOpen = () => workspace === workspaceId && navigation === navigationRevision && detailJob?.job_id === job.job_id;
  await panel.runAction('detail-status', async () => {
    try {
      const summary = await native('status', {job_id:job.job_id, workspace_id:workspace});
      if (stillOpen() && updateDetailJob(summary)) render();
    } catch (error) {
      if (stillOpen() && !quiet) notice(`无法刷新任务详情。${error.message}`);
    }
  });
}
async function refresh(quiet=false) {
  const requestedView = jobView;
  const requestedOffset = offset;
  const requestedFocus = focusJobId;
  const stillCurrent = () => requestedView === jobView && requestedOffset === offset && requestedFocus === focusJobId;
  let applied = false;
  const ran=await panel.refresh(async()=>{
    try {
      const result=await native('list_jobs',{view:requestedView,offset:requestedOffset,limit:pageSize,
        focus_job_id:requestedFocus});
      if (!stillCurrent()) return pageJobs;
      applied = true;
      changingPage = false;
      switchWorkspace(result.workspace_id);
      online=true;
      total = result.total ?? result.jobs?.length ?? 0;
      viewTotals[requestedView] = total;
      $('connection').textContent=connectionText(true);
      if(!quiet)notice();
      pageJobs = result.jobs || [];
      const deleted = new Set(result.deleted_job_ids || []);
      if (detailJob && deleted.has(detailJob.job_id)) closeDetail();
      const row = pageJobs.find(job => job.job_id === detailJob?.job_id);
      if (row) updateDetailJob({...row, gaps:row.gaps ?? detailJob.gaps});
      for (const [jobId, {bugId, replacing}] of pendingRemovals) {
        if (deleted.has(jobId)) {
          pendingRemovals.delete(jobId);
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
      const cached = await call({action:'state'}).catch(() => null);
      if (!stillCurrent()) return pageJobs;
      applied = true;
      changingPage = false;
      online=false;
      if (cached) switchWorkspace(cached.workspace_id);
      $('connection').textContent=connectionText(false,cached?.last_sync);
      if (error.code === 'request_timeout') {
        notice('任务列表读取超时，已显示本地缓存。请点击刷新重试。');
      } else if(!quiet)notice(`无法连接本地助手。请完成本机安装，再点击刷新。${error.message}`);
      const jobs = Object.values(cached?.jobs || {}).filter(job => Boolean(job.archived_at) === (jobView === 'archived'));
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
    changingPage = true;
    render();
    return refresh(quiet);
  }
  if (ran) {
    render();
    await refreshDetailStatus(quiet);
    const job = detailJob;
    if (online && job && details?.job_id === job.job_id && details.revision !== job.revision) {
      await loadMaterials(job.job_id).catch(() => {});
      render();
    }
  }
}
async function action(name,work) {
  const running=panel.runAction(name,()=>work(detailJob?.job_id));
  render();
  try{await running;}catch(error){notice(error.message);}
  render();
}
$('capture').addEventListener('click',()=>action('capture',captureCurrentTab));
$('refresh').addEventListener('click',()=>action('refresh',()=>{
  call({action:'poll'}).catch(()=>{});
  return refresh();
}));
$('detail-refresh').addEventListener('click', () => runRowAction('refresh', detailJob?.job_id));
$('manage').addEventListener('click', showActions);
$('close-actions').addEventListener('click', closeActionPanel);
$('delete-task').addEventListener('click', () => detailJob && runRowAction('delete', detailJob.job_id));
$('cancel-delete').addEventListener('click', () => finishDeletion(false));
$('accept-delete').addEventListener('click', () => finishDeletion(true));
$('cancel-existing').addEventListener('click', () => finishExistingCapture('cancel'));
$('refresh-existing').addEventListener('click', () => finishExistingCapture('refresh'));
$('replace-capture').addEventListener('click', () => finishExistingCapture('replace'));
$('resume-all').addEventListener('click', () => {if (detailJob) runRowAction('resume', detailJob.job_id, true);});
$('toggle-gaps').addEventListener('click', () => {
  gapsExpanded = !gapsExpanded;
  render();
});
$('settings').addEventListener('click',()=>chrome.runtime.openOptionsPage());
function operate(method, params, workspace=workspaceId) {
  return native(method, {...params, workspace_id:workspace, operation_id:crypto.randomUUID()});
}
function confirmDeletion(bugId) {
  if (deletionResolver) return Promise.resolve(false);
  $('delete-title').textContent = `确认删除 Bug ${bugId} 的任务？`;
  $('confirm-delete').hidden = false;
  return new Promise(resolve => {deletionResolver = resolve;});
}
function finishDeletion(confirmed) {
  $('confirm-delete').hidden = true;
  const resolve = deletionResolver;
  deletionResolver = undefined;
  resolve?.(confirmed);
}
function confirmExistingCapture(job) {
  if (existingResolver) return Promise.resolve('cancel');
  $('existing-capture-title').textContent = `Bug ${job.bug_id} 已有采集任务`;
  $('replace-capture').disabled = job.delete_pending;
  $('existing-capture').hidden = false;
  return new Promise(resolve => {existingResolver = resolve;});
}
function finishExistingCapture(choice) {
  $('existing-capture').hidden = true;
  const resolve = existingResolver;
  existingResolver = undefined;
  resolve?.(choice);
}
async function runRowAction(action, jobId, allTargets=false) {
  const workspace = workspaceId;
  const job = findJob(jobId);
  if (!online || !job || rowActions.has(jobId)) return;
  if (action === 'delete' && (!await confirmDeletion(job.bug_id) || workspace !== workspaceId)) return;
  rowActions.add(jobId);
  render();
  try {
    if (action === 'recapture') {
      const snapshot = await readCurrentSnapshot();
      notice();
      await handleExistingCapture(job, snapshot, workspace);
      return;
    }
    if (action === 'archive' || action === 'unarchive') {
      const result = await operate(action + '_jobs', {job_ids:[jobId]}, workspace);
      if (workspace !== workspaceId) return;
      notice(outcomeText(result.items?.[0] || result));
      await refresh(true);
      if (!pageJobs.some(item => item.job_id === jobId)) {
        if (detailJob?.job_id === jobId) closeDetail();
        panel.select('');
        render();
      }
      return;
    }
    const params = {job_id:jobId, workspace_id:workspace};
    if (action === 'resume' && !allTargets && selectedTargets.size) params.target_ids = [...selectedTargets];
    let method = action === 'refresh' ? (details?.job_id === jobId ? 'job_detail' : 'status') :
      action === 'delete' ? 'delete_job' : action;
    let result;
    let message;
    if (action === 'refresh') {
      try {
        result = await native(method, params);
      } catch (error) {
        if (method !== 'job_detail' || error.code !== 'response_too_large') throw error;
        method = 'status';
        result = await native(method, params);
        message = '状态已刷新，材料明细超过显示上限，请查看本地报告';
      }
    } else {
      result = await operate(method, params, workspace);
    }
    if (workspace !== workspaceId) return;
    const summary = method === 'status' ? result : result.job;
    if (result.deleted_job_id) {
      if (detailJob?.job_id === jobId) closeDetail();
      pageJobs = pageJobs.filter(item => item.job_id !== jobId);
      total = Math.max(0, total - 1);
    } else if (summary) {
      pageJobs = pageJobs.map(item => item.job_id === jobId && (summary.revision ?? 0) >= (item.revision ?? 0) ? summary : item);
      if (updateDetailJob(summary) && result.targets && details?.job_id === jobId) {
        setMaterials(jobId, result);
      }
    }
    panel.setJobs(pageJobs);
    message ??= action === 'refresh' ? '状态已刷新' : result.deleted_job_id ?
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
function setMaterials(jobId, result) {
  details = {job_id:jobId, targets:result.targets, revision:result.job.revision};
  const unfinished = new Set(result.targets.filter(item => item.status !== 'done').map(item => item.target_id));
  for (const id of selectedTargets) if (!unfinished.has(id)) selectedTargets.delete(id);
}

async function loadMaterials(jobId) {
  const workspace = workspaceId;
  const request = ++materialRequest;
  const result = await native('job_detail', {job_id:jobId, workspace_id:workspace});
  if (workspace === workspaceId && request === materialRequest && updateDetailJob(result.job)) {
    setMaterials(jobId, result);
  }
}
async function changePage(view, newOffset, focus) {
  navigationRevision++;
  closeDetail();
  document.scrollingElement.scrollTop = 0;
  jobView = view;
  offset = newOffset;
  focusJobId = focus;
  changingPage = true;
  render();
  await refresh(true);
}
$('toggle-archive').addEventListener('click',()=>changePage(jobView === 'archived' ? 'default' : 'archived', 0));
$('recent-tab').addEventListener('click',()=>{
  if (jobView !== 'default') return changePage('default', 0);
});
$('previous-page').addEventListener('click',()=>changePage(jobView, Math.max(0, offset - pageSize)));
$('next-page').addEventListener('click',()=>changePage(jobView, offset + pageSize));
$('show-materials').addEventListener('click', () => {
  if (!details) return action('show-materials', loadMaterials);
  clearDetails();
  render();
});

for(const [id,method,extra] of [['open-report','open',{kind:'report'}],['open-folder','open',{kind:'folder'}],['resume','resume',{}]]) {
  $(id).addEventListener('click',()=>action(id,async jobId=>{
    if(!jobId)return;
    if (method === 'resume' && (!hasCurrentMaterials(detailJob) || !selectedTargets.size ||
      !detailJob.available_actions?.includes('resume'))) return;
    if(id==='open-report')notice('正在整理本地材料并更新报告…');
    const params = {job_id:jobId,...extra};
    if (method === 'resume' && selectedTargets.size) params.target_ids = [...selectedTargets];
    const result = method === 'open' ? await native(method, {...params, workspace_id:workspaceId}) : await operate(method,params);
    if (method === 'open') {
      notice();
    } else {
      const blocked = (result.items || []).filter(item => item.outcome === 'blocked');
      notice([outcomeText(result), ...blocked.map(item => {
        const target = details?.targets.find(target => target.target_id === item.target_id);
        return `${target?.name || item.target_id} · ${outcomeText(item)}`;
      })].join('；'));
      if (details?.job_id === jobId) await loadMaterials(jobId);
    }
    await refresh(true);
    return result?.job;
  }));
}
await refresh();
async function readCurrentSnapshot() {
  notice('正在展开详情并读取当前页面…');
  let tab;
  const {activeTicketTab} = await chrome.storage.session.get('activeTicketTab').catch(() => ({}));
  if (activeTicketTab?.tabId != null) {
    tab = await chrome.tabs.get(activeTicketTab.tabId).catch(() => undefined);
  }
  if (!tab?.id || !/^https?:\/\//i.test(tab.url || '')) {
    [tab] = await chrome.tabs.query({active:true,lastFocusedWindow:true});
  }
  if (!tab?.id || !/^https?:\/\//i.test(tab.url || '')) {
    throw new Error('找不到当前浏览器窗口中的网页标签。请先切到已登录的 iWork 工单，再点击「采集当前工单」。');
  }
  const executeInTicket = options => chrome.scripting.executeScript({target:{tabId:tab.id},...options}).catch(error => {
    if (/cannot access|host permission|not allowed|permission/i.test(error.message)) {
      throw new Error('Chrome 尚未授权扩展读取当前工单。请在当前工单标签页点击工具栏中的扩展图标，再回到面板重试。');
    }
    throw error;
  });
  const {selectors={}}=await chrome.storage.local.get('selectors');
  await executeInTicket({func:autoExpandTicket,args:[{passes:8,waitMs:300}]});
  let capture;
  for(let attempt=0;attempt<5;attempt+=1) {
    const [inventory] = await executeInTicket({func:iworkPageAttachments,args:[tab.url]});
    [capture]=await executeInTicket({func:collectTicket,args:[selectors, inventory?.result?.names || []]});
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
async function captureCurrentTab() {
  const workspace = workspaceId;
  const navigation = navigationRevision;
  const snapshot = await readCurrentSnapshot();
  const result = await native('capture', {snapshot, prompt_existing:true, workspace_id:workspace});
  if (!result || workspace !== workspaceId) return null;
  if (result.outcome === 'existing_job') {
    notice();
    return handleExistingCapture(result.job, snapshot, result.workspace_id);
  }
  notice('采集任务已登记。');
  return revealCapturedJob(result, navigation);
}
async function revealCapturedJob(job, navigation) {
  if (navigation !== navigationRevision) {
    await refresh(true);
    return null;
  }
  await changePage(job.archived_at ? 'archived' : 'default', 0, job.job_id);
  return job;
}
async function handleExistingCapture(job, snapshot, workspace) {
  if (existingResolver || workspace !== workspaceId) return null;
  const choice = await confirmExistingCapture(job);
  if (workspace !== workspaceId) return null;
  const navigation = navigationRevision;
  if (choice === 'refresh') {
    const latest = await native('status', {job_id:job.job_id, workspace_id:workspace});
    if (workspace !== workspaceId) return null;
    const revealed = await revealCapturedJob(latest, navigation);
    notice(`Bug ${job.bug_id} · 状态已刷新`);
    return revealed;
  }
  if (choice !== 'replace') return null;
  const result = await operate('capture', {replace_job_id:job.job_id, snapshot}, workspace);
  if (workspace !== workspaceId) return null;
  if (result.outcome === 'accepted') {
    pendingRemovals.set(job.job_id, {bugId:job.bug_id, replacing:true});
    notice(`Bug ${job.bug_id} · 正在停止旧任务，清理后自动重新采集`);
    await refresh(true);
  } else if (result.outcome === 'completed' && result.job) {
    const revealed = await revealCapturedJob(result.job, navigation);
    notice(`Bug ${job.bug_id} · 已重新建立采集任务`);
    return revealed;
  } else {
    notice(outcomeText(result));
  }
  return null;
}
$('refresh-sources').addEventListener('click',()=>action('refresh-sources',async jobId=>{
  if (!hasCurrentMaterials(detailJob) || !detailJob.available_actions?.includes('resume')) return;
  const workspace = workspaceId;
  const snapshot = await readCurrentSnapshot();
  const result = await operate('refresh_sources',{job_id:jobId,snapshot},workspace);
  if (result.job && ['snapshot_changed','recapture_required'].includes(result.reason_code)) {
    notice(outcomeText(result));
    return handleExistingCapture(result.job, snapshot, workspace);
  }
  if (result.outcome === 'completed') {
    notice('来源已刷新，可以重试未完成的材料。');
    if (workspace === workspaceId && details?.job_id === jobId) await loadMaterials(jobId);
  } else notice(outcomeText(result));
  return result.job;
}));
setInterval(()=>refresh(true),2000);
setInterval(()=>{
  if(detailJob)$('progress-text').textContent=progressView(detailJob).text;
},1000);
