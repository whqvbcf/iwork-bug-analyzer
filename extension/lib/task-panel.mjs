import { jobRows } from './progress.mjs';

// Selection and button state live here, outside the DOM, so async races are
// testable: refreshes never stack, actions pin their job id, and a late
// response never steals a selection the user changed while it was in flight.
export function createTaskPanel() {
  let jobs = [], selected = '', refreshing = false;
  let automaticCapture;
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
    async capture(work, {silent = false} = {}) {
      if (silent) {
        if (automaticCapture || busy.has('capture')) return undefined;
        automaticCapture = Promise.resolve().then(work);
        try { return await automaticCapture; } finally { automaticCapture = undefined; }
      }
      if (busy.has('capture')) return undefined;
      const start = panel.view().selectedId;
      busy.add('capture');
      try {
        await automaticCapture?.catch(() => {});
        const result = await work();
        if (result?.job_id && selected === start) selected = result.job_id;
        return result;
      } finally {busy.delete('capture');}
    },
  };
  return panel;
}
