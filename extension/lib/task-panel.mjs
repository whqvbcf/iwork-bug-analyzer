import { jobRows } from './progress.mjs';

// Selection and button state live here, outside the DOM, so async races are
// testable: refreshes never stack, actions pin their job id, and a late
// response never steals a selection the user changed while it was in flight.
export function createTaskPanel() {
  let jobs = [], selected = '', refreshing = false;
  const busy = new Set();
  const panel = {
    isBusy: name => busy.has(name),
    setJobs(next) {jobs = next;},
    select(id) {selected = id;},
    view() {
      const {rows, selectedId} = jobRows(jobs, selected);
      selected = selectedId;
      return {rows, selectedId, job: jobs.find(job => job.job_id === selectedId)};
    },
    async refresh(fetch) {
      if (refreshing) return false;
      refreshing = true;
      try {jobs = await fetch(); return true;} finally {refreshing = false;}
    },
    async runAction(name, work) {
      if (busy.has(name)) return undefined;
      const start = panel.view().selectedId;
      busy.add(name);
      try {
        const result = await work(start);
        if (result?.job_id && selected === start) selected = result.job_id;
        return result;
      } finally {busy.delete(name);}
    },
  };
  return panel;
}

// Use the same allowed operations for the list and the detail dialog.
export function taskActions(job) {
  const allowed = new Set(job.available_actions);
  const actions = [['refresh', '刷新状态']];
  if (job.delete_pending) return actions;
  if (allowed.has('resume')) actions.push(['resume', '重试未完成材料']);
  if (allowed.has('cancel')) actions.push(['cancel', '取消采集']);
  if (allowed.has('recapture') || allowed.has('unarchive')) actions.push(['recapture', '重新采集']);
  if (allowed.has('archive')) actions.push(['archive', '归档任务']);
  if (allowed.has('unarchive')) actions.push(['unarchive', '移回任务列表']);
  actions.push(['delete', '删除任务']);
  return actions;
}
