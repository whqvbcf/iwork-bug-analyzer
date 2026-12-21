import { NATIVE_HOST, nativeRequest, validateNativeResponse, validateDownloadTask, redactError } from './helpers.mjs';
import { fetchPageImage } from './page-images.mjs';
import { iworkPageAttachments, matchesAttachmentDownload } from './page-attachments.mjs';

function sameAttempt(left, right) {
  return left && left.task_id === right.task_id && left.attempt_id === right.attempt_id && left.workspace_id === right.workspace_id;
}

export class CollectorBridge {
  constructor(browser) {
    this.browser = browser;
    this.summaryWrites = Promise.resolve();
  }

  async clickPageAttachment(task) {
    if (this.pageDownload) throw new Error('另一项工单附件正在等待浏览器下载');
    let timer;
    const marker = `${crypto.randomUUID()}${task.name.match(/\.[a-z0-9]{1,12}$/i)?.[0] || ''}`;
    const pending = {};
    const started = new Promise(resolve => {
      pending.accept = resolve;
      timer = setTimeout(() => { pending.expired = true; resolve(); }, 15000);
    });
    this.pageDownload = pending;
    const filenames = this.browser.downloads.onDeterminingFilename;
    const nameDownload = (item, suggest) => {
      if (pending.matched || pending.expired || !matchesAttachmentDownload(item, task.name, task.page_url, marker)) {
        suggest();
        return;
      }
      pending.matched = true;
      suggest({filename:task.relative_path, conflictAction:'overwrite'});
      pending.accept(item.id);
    };
    try {
      filenames.addListener(nameDownload);
      const launched = this.browser.scripting.executeScript({
        target: {tabId:task.page_tab_id}, world:'MAIN', func:iworkPageAttachments, args:[task.page_url, task.name, marker]
      }).then(([capture]) => {
        if (!capture?.result?.ok) throw new Error(capture?.result?.error || '请打开原工单页面后重试附件下载');
        if (!capture.result.downloadUrl || pending.matched || pending.expired) return started;
        const url = new URL(capture.result.downloadUrl);
        if (url.origin !== 'https://devops-obs.faw.cn' || url.username || url.password) {
          throw new Error('附件下载地址不属于 iWork 存储');
        }
        pending.matched = true;
        clearTimeout(timer);
        return this.browser.downloads.download({url:url.href, filename:task.relative_path,
          saveAs:false, conflictAction:'overwrite'}).catch(() => { throw new Error('iWork 附件下载无法启动'); });
      });
      const id = await Promise.race([launched, started]);
      if (id === undefined) throw new Error('等待浏览器启动附件下载超时，请检查 Chrome 下载记录后重试');
      return id;
    } finally {
      clearTimeout(timer);
      filenames.removeListener(nameDownload);
      await this.browser.scripting.executeScript({
        target: {tabId:task.page_tab_id}, world:'MAIN', func:iworkPageAttachments, args:[task.page_url, task.name, marker, true]
      }).catch(() => {});
      this.pageDownload = null;
    }
  }

  ensureStorage() {
    if (!this.storageReady) {
      const storage = this.browser.storage.local;
      this.storageReady = (async () => {
        const {collectorSummaries, collectorReceipts, collectorState} = await storage.get([
          'collectorSummaries', 'collectorReceipts', 'collectorState'
        ]);
        if (!collectorState) return;
        const {jobs = {}, downloads = {}, outbox = [], last_error = '', last_sync} = collectorState;
        const writes = {};
        if (!collectorSummaries) writes.collectorSummaries = {jobs, last_error, last_sync};
        if (!collectorReceipts) writes.collectorReceipts = {downloads, outbox};
        if (Object.keys(writes).length) await storage.set(writes);
        await storage.remove('collectorState');
      })().catch(error => {
        this.storageReady = null;
        throw error;
      });
    }
    return this.storageReady;
  }

  async load() {
    await this.ensureStorage();
    const {collectorSummaries, collectorReceipts} = await this.browser.storage.local.get([
      'collectorSummaries', 'collectorReceipts'
    ]);
    const state = {jobs: {}, last_error: '', downloads: {}, outbox: [], ...collectorSummaries, ...collectorReceipts};
    if (state.workspace_id) state.jobs = state.workspaces?.[state.workspace_id] || {};
    return state;
  }

  async saveReceipts({downloads, outbox}) {
    await this.browser.storage.local.set({collectorReceipts: {downloads, outbox}});
  }

  updateSummaries(update) {
    const write = this.summaryWrites.then(async () => {
      await this.ensureStorage();
      const storage = this.browser.storage.local;
      const {collectorSummaries} = await storage.get('collectorSummaries');
      const summaries = {jobs: {}, last_error: '', ...collectorSummaries};
      update(summaries);
      await storage.set({collectorSummaries: summaries});
    });
    this.summaryWrites = write.catch(() => {});
    return write;
  }

  async send(method, params = {}) {
    const request=nativeRequest(method,params);
    try {return validateNativeResponse(await this.browser.runtime.sendNativeMessage(NATIVE_HOST,request),request.id);}
    catch(error) {error.message=redactError(error.message);throw error;}
  }

  async request(method, params = {}, {browserWork = true} = {}) {
    if(browserWork && method==='capture' && params.retry_failed===true) {
      const state=await this.load();
      await this.reconcile(state);
      await this.flush(state);
    }
    const result=await this.send(method,params);
    const jobs = result?.jobs || [result?.job, ...(result?.items || []).map(item => item.job), result].filter(job => job?.job_id);
    let currentPage;
    if (jobs.length || result?.workspace_id) {
      await this.updateSummaries(state => {
        if (result.workspace_id && !params.workspace_id) state.workspace_id = result.workspace_id;
        const workspace = params.workspace_id || result.workspace_id || state.workspace_id;
        const cache = workspace ? (state.workspaces ??= {})[workspace] ??= {} : state.jobs;
        const deleted = workspace ? (state.deletedJobs ??= {})[workspace] ??= {} : {};
        for (const jobId of result.deleted_job_ids || (result.deleted_job_id ? [result.deleted_job_id] : [])) {
          deleted[jobId] = true;
          delete cache[jobId];
          delete state.jobs[jobId];
        }
        for (const summary of jobs) {
          const previous = cache[summary.job_id];
          const revision = summary.revision ?? 0;
          const previousRevision = previous?.revision ?? 0;
          if (deleted[summary.job_id] || revision < previousRevision) continue;
          cache[summary.job_id] = revision === previousRevision && Array.isArray(previous?.gaps) &&
            !Array.isArray(summary.gaps) ? {...summary, gaps:previous.gaps} : summary;
        }
        if (Array.isArray(result.jobs)) {
          currentPage = jobs.map(summary => {
            const cached = cache[summary.job_id];
            if (!cached || Array.isArray(summary.gaps)) return cached;
            const {gaps, ...row} = cached;
            return row;
          })
            .filter(summary => summary && (!result.view || Boolean(summary.archived_at) === (result.view === 'archived')));
        }
        state.last_error='';
        state.last_sync = new Date().toISOString();
      });
    }
    if(browserWork && (method==='resume' || (method==='capture' && params.retry_failed===true))) {
      const state=await this.load();
      const reset=new Set();
      const jobId=result?.job_id || params.job_id;
      for(const [id,item] of Object.entries(state.downloads)) {
        if(item.job_id===jobId && item.status==='failed' && !item.attempt_id) {
          reset.add(id);
          delete state.downloads[id];
        }
      }
      if (reset.size) {
        state.outbox=state.outbox.filter(entry=>entry.attempt_id || !reset.has(entry.task_id));
        await this.saveReceipts(state);
      }
    }
    return currentPage ? {...result, jobs:currentPage} : result;
  }

  queueResult(state, record, status, extra = {}) {
    if(record.status===status && state.outbox.some(entry=>sameAttempt(entry,record)&&entry.status===status)) return;
    record.status=status;
    state.outbox.push({task_id:record.task_id,download_id:record.download_id ?? null,status,attempt_id:record.attempt_id,workspace_id:record.workspace_id,...extra});
  }

  async forgetDownload(state, attempt) {
    const record = state.downloads[attempt.task_id];
    if (!sameAttempt(record, attempt)) return;
    if (record.download_id !== undefined && !['complete', 'failed'].includes(record.status)) {
      try {
        const matches = await this.browser.downloads.search({id:record.download_id});
        if (matches.some(item => item.state === 'in_progress' && (!record.relative_path ||
          item.filename?.replaceAll('\\', '/').endsWith('/' + record.relative_path)))) {
          await this.browser.downloads.cancel(record.download_id);
        }
      } catch {}
    }
    delete state.downloads[attempt.task_id];
  }

  async confirmRevocation(state, attempt) {
    const record = state.downloads[attempt.task_id];
    const path = attempt.relative_path || (sameAttempt(record, attempt) && record.relative_path);
    const id = attempt.download_id ?? (sameAttempt(record, attempt) ? record.download_id : undefined);
    const query = path ? {state:'in_progress'} : id == null ? {} : {id};
    const matching = item => item.state === 'in_progress' &&
      (path ? item.filename?.replaceAll('\\', '/').endsWith('/' + path) : id != null && item.id === id);
    try {
      const matches = await this.browser.downloads.search(query);
      for (const item of matches.filter(matching)) {
        try { await this.browser.downloads.cancel(item.id); } catch {}
      }
      if ((await this.browser.downloads.search(query)).some(matching)) return;
    } catch {
      return;
    }
    if (sameAttempt(record, attempt)) delete state.downloads[attempt.task_id];
    await this.send('browser_result', {task_id: attempt.task_id, attempt_id: attempt.attempt_id,
      workspace_id: attempt.workspace_id, status: 'cancel_ack'});
  }

  async flush(state, deferred = new Set()) {
    const receipts = [...state.outbox];
    for (let receipt of receipts) {
      if (deferred.has(receipt)) continue;
      const index = state.outbox.indexOf(receipt);
      let result;
      try {
        result = await this.send('browser_result', receipt);
      } catch (error) {
        if (!['collector_error', 'handoff_rejected'].includes(error.code)) throw error;
        const rejected = error.code === 'handoff_rejected' || (!receipt.attempt_id && error.code === 'collector_error');
        if (receipt.status === 'complete' && rejected) {
          const {path, ...scope} = receipt;
          receipt = {...scope, status: 'failed', error: `附件交接失败：${redactError(error.message)}；请检查下载目录后重试`};
          state.outbox[index] = receipt;
          const record = state.downloads[receipt.task_id];
          if (sameAttempt(record, receipt)) record.status = 'failed';
          await this.saveReceipts(state);
          try {
            result = await this.send('browser_result', receipt);
          } catch (failure) {
            if (failure.code !== 'collector_error') throw failure;
            deferred.add(receipt);
            continue;
          }
        } else {
          deferred.add(receipt);
          continue;
        }
      }
      if (result?.receipt === 'workspace_mismatch' && receipt.workspace_id) {
        deferred.add(receipt);
        continue;
      }
      if (['stale_attempt', 'revoked', 'unknown_task'].includes(result?.receipt)) {
        await this.forgetDownload(state, receipt);
      }
      state.outbox.splice(index, 1);
      await this.saveReceipts(state);
    }
  }

  async reconcile(state) {
    for(const record of Object.values(state.downloads)) {
      if(['complete','failed'].includes(record.status)) continue;
      const matches=await this.browser.downloads.search(record.download_id===undefined?{}:{id:record.download_id});
      const item=matches.find(file=>file.filename.replaceAll('\\','/').endsWith('/'+record.relative_path));
      if(!item) {
        if(record.download_id!==undefined) this.queueResult(state,record,'failed',{error:'浏览器下载记录不存在，请重新采集或恢复任务'});
        continue;
      }
      if(record.download_id===undefined) {
        record.download_id=item.id;
        this.queueResult(state,record,'started');
      }
      if(item.state==='complete') this.queueResult(state,record,'complete',{path:item.filename});
      else if(item.state==='interrupted') this.queueResult(state,record,'failed',{error:item.error || '浏览器下载中断'});
    }
    if (state.outbox.length) await this.saveReceipts(state);
  }

  async poll() {
    const state=await this.load();
    try {
      // Browser reconciliation happens even while the local helper is unavailable.
      await this.reconcile(state);
      const deferred = new Set();
      await this.flush(state, deferred);
      const {tasks, revoked = []}=await this.send('browser_poll');
      if(!Array.isArray(tasks)) throw new Error('本地助手下载队列格式不正确');
      let receiptsChanged = false;
      if (revoked.length) {
        for (const attempt of revoked) await this.confirmRevocation(state, attempt);
        receiptsChanged = true;
      }
      for (const record of Object.values(state.downloads)) {
        const workspace = record.workspace_id || state.workspace_id;
        if (state.deletedJobs?.[workspace]?.[record.job_id] && ['complete', 'failed'].includes(record.status)) {
          delete state.downloads[record.task_id];
          receiptsChanged = true;
        }
      }
      if (receiptsChanged) await this.saveReceipts(state);
      for(const untrusted of tasks) {
        const task=validateDownloadTask(untrusted);
        let previous=state.downloads[task.task_id];
        if (previous && !sameAttempt(previous, task)) {
          await this.forgetDownload(state, previous);
          previous = undefined;
        }
        if(previous && previous.status!=='starting') continue;
        const record=previous || {task_id:task.task_id,job_id:task.job_id,name:task.name,relative_path:task.relative_path,attempt_id:task.attempt_id,workspace_id:task.workspace_id,status:'starting'};
        state.downloads[task.task_id]=record;
        await this.saveReceipts(state);
        try {
          // No auth URL is persisted in extension storage. Chromium supplies session cookies.
          let downloadUrl = task.url;
          if (task.page_fetch) {
            const [capture] = await this.browser.scripting.executeScript({
              target: {tabId: task.page_tab_id}, world: 'MAIN', func: fetchPageImage,
              args: [task.url, task.page_url]
            });
            if (!capture?.result?.ok && !capture?.result?.browser_fallback) throw new Error(capture?.result?.error || '评论图片读取失败，请保持原工单页面打开');
            if (capture.result.ok) downloadUrl = capture.result.url;
          }
          record.download_id = task.page_click ? await this.clickPageAttachment(task) :
            await this.browser.downloads.download({url:downloadUrl,filename:task.relative_path,saveAs:false,conflictAction:'overwrite'});
          this.queueResult(state,record,'started');
        } catch(error) {this.queueResult(state,record,'failed',{error:redactError(error.message) || '浏览器无法下载此文件'});}
        await this.saveReceipts(state);
        await this.flush(state, deferred);
      }
      await this.updateSummaries(summaries => {
        summaries.last_error = '';
        summaries.last_sync = new Date().toISOString();
      });
      return this.load();
    } catch(error) {
      await this.updateSummaries(summaries => {
        summaries.last_error = redactError(error.message) || '本地助手连接失败';
      });
      throw error;
    }
  }
}
