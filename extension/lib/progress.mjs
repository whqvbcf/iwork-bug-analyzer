const stages={queued:'排队中',captured:'已建立任务',preparing:'准备采集',searching:'正在检索',
  downloading:'正在下载',extracting:'正在解压',verifying:'正在校验',processing:'正在处理',
  waiting_browser:'等待浏览器附件',waiting:'等待补充',partial:'有缺口',
  ready:'采集完成',complete:'采集完成',completed:'采集完成',done:'采集完成',
  failed:'采集失败',cancelled:'已取消',interrupted:'任务已中断',blocked:'任务被阻塞',cancelling:'正在取消'};

function stageLabel(job) {
  if (job.delete_pending) return '正在删除';
  return stages[job.progress?.phase] || stages[job.status] || '处理中';
}

function tone(job) {
  if (job.delete_pending || job.status === 'cancelled') return 'muted';
  if (['failed','blocked','interrupted'].includes(job.status) || job.progress?.failed) return 'error';
  if (job.status === 'partial' || job.status === 'waiting_browser') return 'warning';
  if (['ready','complete','completed','done'].includes(job.status)) return 'success';
  return 'active';
}

function updatedLabel(time) {
  if (!Number.isFinite(time)) return '';
  const date = new Date(time);
  const pad = n => String(n).padStart(2, '0');
  return date.toDateString() === new Date().toDateString()
    ? `${pad(date.getHours())}:${pad(date.getMinutes())}`
    : `${date.getMonth()+1}/${date.getDate()}`;
}

export function progressView(job,now=Date.now()) {
  const progress=job.progress||{};
  const active=['processing','running','collecting','queued','captured'].includes(job.status);
  const total=Number(progress.total)||0,completed=Number(progress.completed)||0;
  const parts=[`材料 ${completed} / ${total} 已完成`];
  if(progress.failed)parts.push(`${progress.failed} 项失败`);
  const seconds=Math.max(0,Math.floor((now-Date.parse(progress.started_at))/1000));
  if(active&&Number.isFinite(seconds))parts.push(`已用 ${seconds>=60?`${Math.floor(seconds/60)}分`:''}${seconds%60}秒`);
  if(progress.expanded_bytes)parts.push(`已展开 ${(progress.expanded_bytes/1048576).toFixed(1)} MiB`);
  if(progress.files_done)parts.push(`${progress.files_done} 个文件`);
  if(job.waiting_count)parts.push(`${job.waiting_count} 项浏览器附件待处理`);
  return {tone:tone(job),stage:stageLabel(job),
    name:active?progress.name||'正在准备材料…':'',text:parts.join(' · '),active,
    percent:total?Math.min(100,completed/total*100):null};
}

const ACTIVE_STATUSES=new Set(['processing','running','collecting','queued','captured','waiting_browser','interrupted','blocked','cancelling']);
const TERMINAL_STATUSES=new Set(['ready','partial','completed','complete','done','failed','cancelled']);

export function connectionText(online,lastSync){
  if(online)return '本地助手已连接';
  const time=Date.parse(lastSync);
  if(!Number.isFinite(time))return '本地助手未连接';
  return `本地助手未连接 · 缓存于 ${new Date(time).toLocaleString('zh-CN',{hour12:false})}`;
}

// Row models stay free of elapsed-time text so a cached list never looks stale.
export function jobRows(jobs,selectedId) {
  const indexed=jobs.map((job,index)=>{
    const progress=job.progress||{};
    const total=Number(progress.total)||0,completed=Number(progress.completed)||0;
    const time=Date.parse(job.updated_at);
    return {index,time:Number.isFinite(time)?time:-Infinity,
      row:{job_id:job.job_id,bug_id:job.bug_id,
        stage:stageLabel(job),
        title:job.title, timeLabel:updatedLabel(time), tone:tone(job),
        active:ACTIVE_STATUSES.has(job.status),terminal:TERMINAL_STATUSES.has(job.status),
        completed,total,failed:Number(progress.failed)||0,waiting:Number(job.waiting_count)||0,
        percent:total?Math.min(100,completed/total*100):null}};
  });
  indexed.sort((a,b)=>(a.row.active?0:1)-(b.row.active?0:1)
    ||(a.time===b.time?0:(b.time>a.time?1:-1))||a.index-b.index);
  const rows=indexed.map(entry=>entry.row);
  return {rows,selectedId:rows.some(row=>row.job_id===selectedId)?selectedId:rows[0]?.job_id||''};
}
